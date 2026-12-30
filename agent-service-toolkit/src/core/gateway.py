"""Model Gateway with rate limiting, bounded jittered retry, circuit breaking, fallback, and degraded outage outputs."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import socket
import threading
import time
import weakref
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Callable
from urllib.parse import urlparse

from langchain_core.runnables import Runnable

logger = logging.getLogger(__name__)


class GatewayRateLimitError(RuntimeError):
    """Raised when client-side RPM or concurrency quota is exhausted."""

    status_code = 429


class AllProvidersUnavailableError(RuntimeError):
    """Raised when primary and fallback providers both fail transient or circuit checks."""

    def __init__(self, message: str, *, primary_error: str | None = None, fallback_error: str | None = None):
        super().__init__(message)
        self.primary_error = primary_error
        self.fallback_error = fallback_error


class RateLimiter:
    """Bounded concurrency + sliding-window RPM limiter for upstream LLM calls."""

    def __init__(
        self,
        *,
        max_concurrency: int = 16,
        max_rpm: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_concurrency = max(1, int(max_concurrency))
        self.max_rpm = max(0, int(max_rpm))
        self.clock = clock
        self._sync_sem = threading.BoundedSemaphore(self.max_concurrency)
        self._async_sems: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
            weakref.WeakKeyDictionary()
        )
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()

    def _get_async_sem(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._async_sems.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self.max_concurrency)
            self._async_sems[loop] = sem
        return sem

    def _consume_rpm(self) -> None:
        if self.max_rpm <= 0:
            return
        now = self.clock()
        cutoff = now - 60.0
        with self._lock:
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self.max_rpm:
                raise GatewayRateLimitError(f"model gateway RPM limit ({self.max_rpm}) reached")
            self._timestamps.append(now)

    @contextmanager
    def sync_slot(self, *, timeout: float = 5.0):
        acquired = self._sync_sem.acquire(timeout=max(0.01, float(timeout)))
        if not acquired:
            raise GatewayRateLimitError("model gateway concurrency limit reached")
        try:
            self._consume_rpm()
            yield
        finally:
            self._sync_sem.release()

    @asynccontextmanager
    async def async_slot(self, *, timeout: float = 5.0):
        sem = self._get_async_sem()
        try:
            await asyncio.wait_for(sem.acquire(), timeout=max(0.01, float(timeout)))
        except TimeoutError:
            raise GatewayRateLimitError("model gateway concurrency limit reached") from None
        try:
            self._consume_rpm()
            yield
        finally:
            sem.release()

    async def async_acquire_slot(self, *, timeout: float = 5.0):
        sem = self._get_async_sem()
        try:
            await asyncio.wait_for(sem.acquire(), timeout=max(0.01, float(timeout)))
        except TimeoutError:
            raise GatewayRateLimitError("model gateway concurrency limit reached") from None
        try:
            self._consume_rpm()
        except Exception:
            sem.release()
            raise

    def release_slot(self) -> None:
        sem = self._async_sems.get(asyncio.get_running_loop())
        if sem is not None:
            sem.release()


class RetryPolicy:
    """Bounded exponential backoff with jitter for recoverable transient model errors."""

    def __init__(
        self,
        *,
        max_retries: int = 0,
        base_delay_seconds: float = 0.15,
        max_delay_seconds: float = 1.5,
        jitter_ratio: float = 0.2,
        rng: Callable[[], float] = random.random,
    ):
        self.max_retries = max(0, int(max_retries))
        self.base_delay_seconds = max(0.0, float(base_delay_seconds))
        self.max_delay_seconds = max(self.base_delay_seconds, float(max_delay_seconds))
        self.jitter_ratio = max(0.0, min(float(jitter_ratio), 1.0))
        self.rng = rng

    def delay_for(self, attempt_index: int) -> float:
        raw = min(self.max_delay_seconds, self.base_delay_seconds * (2**attempt_index))
        jitter = raw * self.jitter_ratio * self.rng()
        return round(raw + jitter, 4)


class RedisBreakerBackend:
    """Best-effort multi-worker shared circuit state over RESP2 Redis (`SETEX`/`INCR`/`DEL`)."""

    def __init__(self, redis_url: str, *, key_prefix: str = "archivemind:cb:default", timeout: float = 1.5):
        parsed = urlparse(redis_url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 6379
        self.password = parsed.password
        self.db = int((parsed.path or "/0").lstrip("/") or "0")
        self.key_fail = f"{key_prefix}:failures"
        self.key_open = f"{key_prefix}:open"
        self.timeout = timeout

    def _cmd(self, *parts: str):
        def _enc(cmd: tuple[str, ...]) -> bytes:
            out = [f"*{len(cmd)}\r\n".encode()]
            for item in cmd:
                b = str(item).encode("utf-8")
                out.append(f"${len(b)}\r\n".encode() + b + b"\r\n")
            return b"".join(out)

        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.settimeout(self.timeout)
            f = sock.makefile("rb")
            if self.password:
                sock.sendall(_enc(("AUTH", self.password)))
                f.readline()
            if self.db:
                sock.sendall(_enc(("SELECT", str(self.db))))
                f.readline()
            sock.sendall(_enc(tuple(str(p) for p in parts)))
            line = f.readline().decode("utf-8", "replace").strip()
            if line.startswith(":"):
                return int(line[1:])
            if line.startswith("$"):
                n = int(line[1:])
                if n < 0:
                    return None
                val = f.read(n).decode("utf-8", "replace")
                f.read(2)
                return val
            return line

    def is_open(self) -> bool:
        try:
            return self._cmd("GET", self.key_open) is not None
        except OSError:
            return False

    def record_failure(self, threshold: int, cooldown_seconds: float) -> bool:
        try:
            cnt = int(self._cmd("INCR", self.key_fail) or 1)
            self._cmd("EXPIRE", self.key_fail, str(max(60, int(cooldown_seconds) * 2)))
            if cnt >= threshold:
                self._cmd("SET", self.key_open, "1", "EX", str(max(1, int(cooldown_seconds))))
                return True
            return False
        except OSError:
            return False

    def record_success(self) -> None:
        try:
            self._cmd("DEL", self.key_fail, self.key_open)
        except OSError:
            pass


class CircuitBreaker:
    """Thread-safe consecutive-failure circuit breaker with cooldown window and optional Redis sync."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        shared_backend: RedisBreakerBackend | Any | None = None,
    ):
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self.clock = clock
        self.shared_backend = shared_backend
        self._failures = 0
        self._opened_until = 0.0
        self._lock = threading.Lock()

    def is_open(self) -> bool:
        with self._lock:
            local_open = self.clock() < self._opened_until
        if local_open:
            return True
        if self.shared_backend is not None:
            return bool(self.shared_backend.is_open())
        return False

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_until = 0.0
        if self.shared_backend is not None:
            self.shared_backend.record_success()

    def record_failure(self) -> bool:
        with self._lock:
            self._failures += 1
            local_tripped = False
            if self._failures >= self.failure_threshold:
                self._opened_until = self.clock() + self.cooldown_seconds
                local_tripped = True
        remote_tripped = False
        if self.shared_backend is not None:
            remote_tripped = bool(self.shared_backend.record_failure(self.failure_threshold, self.cooldown_seconds))
        return local_tripped or remote_tripped

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self.clock()
            return {
                "failures": self._failures,
                "open": now < self._opened_until,
                "remaining_cooldown_seconds": round(max(0.0, self._opened_until - now), 2),
            }


def _is_transient_error(exc: Exception) -> bool:
    name = type(exc).__name__
    msg = str(exc).lower()
    if name in (
        "APIConnectionError",
        "APITimeoutError",
        "RateLimitError",
        "InternalServerError",
        "ServiceUnavailableError",
        "TimeoutError",
        "ConnectError",
        "ReadTimeout",
        "GatewayRateLimitError",
    ):
        return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and (status == 429 or status >= 500):
        return True
    return any(tok in msg for tok in ("timeout", "timed out", "connection", "rate limit", "429", "502", "503", "504"))


def build_degraded_assessment(
    sources: list[dict[str, Any]],
    findings: list[str],
    reason: str = "MODEL_UNAVAILABLE",
) -> str:
    """Build a schema-valid, strictly verbatim-grounded fallback report when all LLM providers fail."""
    citations = []
    for src in sources:
        content = str(src.get("content") or "").strip()
        if content:
            citations.append({"source_id": str(src["id"]), "quote": content[:120]})
        if len(citations) >= 2:
            break
    if not citations:
        raise ValueError("Cannot construct degraded assessment without source evidence")
    finding_note = f"规则核验发现待处理项：{'、'.join(str(f) for f in findings)}。" if findings else "前置规则核验无新增阻塞项。"
    payload = {
        "summary": f"[模型降级兜底：{reason}] 模型服务暂不可用，系统已保留经授权的业务事实与制度原文供人工直接复核。{finding_note}",
        "observations": [
            f"已采集并固定 {len(sources)} 份受权来源快照。",
            finding_note,
        ],
        "uncertainties": ["当前报告由系统在模型熔断降级状态下生成，未经过大模型自然语言推理，须人工最终裁定。"],
        "citations": citations,
        "suggested_next_steps": ["由具备权限的审核人员依据引用原文进行人工复核确认，并在模型恢复后按需重跑。"],
    }
    return json.dumps(payload, ensure_ascii=False)


class ResilientChatModel(Runnable):
    """Wraps primary/fallback chat models with rate limiting, jittered retry, circuit breaker, and failover."""

    def __init__(
        self,
        primary: Any,
        fallback: Any | None = None,
        *,
        breaker: CircuitBreaker | None = None,
        rate_limiter: RateLimiter | None = None,
        retry_policy: RetryPolicy | None = None,
        request_timeout: float | None = None,
    ):
        super().__init__()
        self.primary = primary
        self.fallback = fallback
        self.breaker = breaker or CircuitBreaker()
        self.rate_limiter = rate_limiter
        self.retry_policy = retry_policy or RetryPolicy()
        self.request_timeout = request_timeout

    def __getattr__(self, name: str) -> Any:
        return getattr(self.primary, name)

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        p_bound = self.primary.bind_tools(tools, tool_choice=tool_choice, **kwargs)
        f_bound = (
            self.fallback.bind_tools(tools, tool_choice=tool_choice, **kwargs)
            if self.fallback is not None
            else None
        )
        return ResilientChatModel(
            p_bound,
            f_bound,
            breaker=self.breaker,
            rate_limiter=self.rate_limiter,
            retry_policy=self.retry_policy,
            request_timeout=self.request_timeout,
        )

    def bind(self, **kwargs):
        p_bound = self.primary.bind(**kwargs) if hasattr(self.primary, "bind") else self.primary
        f_bound = (
            (self.fallback.bind(**kwargs) if hasattr(self.fallback, "bind") else self.fallback)
            if self.fallback is not None
            else None
        )
        return ResilientChatModel(
            p_bound,
            f_bound,
            breaker=self.breaker,
            rate_limiter=self.rate_limiter,
            retry_policy=self.retry_policy,
            request_timeout=self.request_timeout,
        )

    def _call_fallback_sync(self, primary_exc: Exception | None, input, config=None, **kwargs):
        if self.fallback is None:
            raise AllProvidersUnavailableError(
                "Primary provider unavailable and no fallback configured",
                primary_error=type(primary_exc).__name__ if primary_exc else "CircuitOpen",
            ) from primary_exc
        try:
            return self.fallback.invoke(input, config, **kwargs)
        except Exception as fb_exc:
            raise AllProvidersUnavailableError(
                f"Both primary and fallback providers failed ({type(fb_exc).__name__})",
                primary_error=type(primary_exc).__name__ if primary_exc else "CircuitOpen",
                fallback_error=type(fb_exc).__name__,
            ) from fb_exc

    async def _call_fallback_async(self, primary_exc: Exception | None, input, config=None, **kwargs):
        if self.fallback is None:
            raise AllProvidersUnavailableError(
                "Primary provider unavailable and no fallback configured",
                primary_error=type(primary_exc).__name__ if primary_exc else "CircuitOpen",
            ) from primary_exc
        try:
            coro = self.fallback.ainvoke(input, config, **kwargs)
            return await (asyncio.wait_for(coro, timeout=self.request_timeout) if self.request_timeout else coro)
        except Exception as fb_exc:
            raise AllProvidersUnavailableError(
                f"Both primary and fallback providers failed ({type(fb_exc).__name__})",
                primary_error=type(primary_exc).__name__ if primary_exc else "CircuitOpen",
                fallback_error=type(fb_exc).__name__,
            ) from fb_exc

    def invoke(self, input, config=None, **kwargs):
        if self.breaker.is_open():
            return self._call_fallback_sync(None, input, config, **kwargs)
        last_exc: Exception | None = None
        for attempt in range(self.retry_policy.max_retries + 1):
            try:
                if self.rate_limiter is not None:
                    with self.rate_limiter.sync_slot():
                        res = self.primary.invoke(input, config, **kwargs)
                else:
                    res = self.primary.invoke(input, config, **kwargs)
                self.breaker.record_success()
                return res
            except Exception as exc:
                if not _is_transient_error(exc):
                    raise
                last_exc = exc
                if attempt < self.retry_policy.max_retries:
                    delay = self.retry_policy.delay_for(attempt)
                    if delay > 0:
                        time.sleep(delay)
        opened = self.breaker.record_failure()
        logger.warning("Primary model failed (%s); routing to fallback (circuit_open=%s)",
                       type(last_exc).__name__, opened)
        return self._call_fallback_sync(last_exc, input, config, **kwargs)

    async def ainvoke(self, input, config=None, **kwargs):
        if self.breaker.is_open():
            return await self._call_fallback_async(None, input, config, **kwargs)
        last_exc: Exception | None = None
        for attempt in range(self.retry_policy.max_retries + 1):
            try:
                if self.rate_limiter is not None:
                    async with self.rate_limiter.async_slot():
                        coro = self.primary.ainvoke(input, config, **kwargs)
                        res = await (asyncio.wait_for(coro, timeout=self.request_timeout) if self.request_timeout else coro)
                else:
                    coro = self.primary.ainvoke(input, config, **kwargs)
                    res = await (asyncio.wait_for(coro, timeout=self.request_timeout) if self.request_timeout else coro)
                self.breaker.record_success()
                return res
            except Exception as exc:
                if not _is_transient_error(exc):
                    raise
                last_exc = exc
                if attempt < self.retry_policy.max_retries:
                    delay = self.retry_policy.delay_for(attempt)
                    if delay > 0:
                        await asyncio.sleep(delay)
        opened = self.breaker.record_failure()
        logger.warning("Primary model failed (%s); routing to fallback (circuit_open=%s)",
                       type(last_exc).__name__, opened)
        return await self._call_fallback_async(last_exc, input, config, **kwargs)

    async def _stream_fallback(self, primary_exc: Exception | None, input, config=None, **kwargs):
        if self.fallback is None:
            raise AllProvidersUnavailableError(
                "Primary stream failed and no fallback configured",
                primary_error=type(primary_exc).__name__ if primary_exc else "CircuitOpen",
            ) from primary_exc
        try:
            async for chunk in self.fallback.astream(input, config, **kwargs):
                yield chunk
        except Exception as fb_exc:
            raise AllProvidersUnavailableError(
                f"Both primary and fallback streams failed ({type(fb_exc).__name__})",
                primary_error=type(primary_exc).__name__ if primary_exc else "CircuitOpen",
                fallback_error=type(fb_exc).__name__,
            ) from fb_exc

    async def astream(self, input, config=None, **kwargs):
        if self.breaker.is_open():
            async for chunk in self._stream_fallback(None, input, config, **kwargs):
                yield chunk
            return
        last_exc: Exception | None = None
        for attempt in range(self.retry_policy.max_retries + 1):
            emitted = False
            try:
                if self.rate_limiter is not None:
                    async with self.rate_limiter.async_slot():
                        async for chunk in self.primary.astream(input, config, **kwargs):
                            emitted = True
                            yield chunk
                else:
                    async for chunk in self.primary.astream(input, config, **kwargs):
                        emitted = True
                        yield chunk
                self.breaker.record_success()
                return
            except Exception as exc:
                if emitted or not _is_transient_error(exc):
                    raise
                last_exc = exc
                if attempt < self.retry_policy.max_retries:
                    delay = self.retry_policy.delay_for(attempt)
                    if delay > 0:
                        await asyncio.sleep(delay)
        opened = self.breaker.record_failure()
        logger.warning("Primary model stream failed before first chunk (%s); routing to fallback (circuit_open=%s)",
                       type(last_exc).__name__, opened)
        async for chunk in self._stream_fallback(last_exc, input, config, **kwargs):
            yield chunk
