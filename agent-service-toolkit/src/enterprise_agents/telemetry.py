"""Actual OpenTelemetry spans persisted alongside the ledger, with no raw inputs.

Three things this file is careful about:

* **The local JSONL export is always on.** It is the only artefact the offline verification
  can read, so telemetry is checkable without a collector, a network or credentials.
* **Remote export is opt-in and never blocks the request.** Langfuse (or any OTLP/HTTP
  endpoint) is attached through a batch processor; an unreachable endpoint degrades to "no
  remote spans" and never to "the business call failed".
* **Attributes are filtered, not trusted.** A span that carries a session cookie, an
  Authorization header or raw archive content is a leak with a convenient name. Values are
  passed through a denylist and a length cap before they reach any exporter.
"""
from contextlib import contextmanager
from functools import wraps
import asyncio
import base64
import json
import os
import threading

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (BatchSpanProcessor, SimpleSpanProcessor,
                                            SpanExporter, SpanExportResult)
from opentelemetry.trace import Status, StatusCode

import trace_context

_LOCK = threading.Lock()
# Attribute names that must never be exported, whatever a caller passes.
DENY = ("session", "cookie", "authorization", "token", "password", "secret", "credential",
        "content", "payload", "body", "draft")
MAX_VALUE = 200


def safe_attributes(attributes):
    """Drop anything that looks like a credential or a document, and cap the rest."""
    cleaned = {}
    for key, value in (attributes or {}).items():
        name = str(key)
        if any(word in name.lower() for word in DENY):
            continue
        if isinstance(value, (int, float, bool)):
            cleaned[name] = value
        elif value is None:
            continue
        else:
            cleaned[name] = str(value)[:MAX_VALUE]
    return cleaned


class LocalExporter(SpanExporter):
    def __init__(self, path):
        self.path = path

    def export(self, spans):
        # Only attributes deliberately assigned below are exported. Exceptions
        # are represented by type, never their messages/headers or stack values.
        try:
            with _LOCK:
                if self.path.exists() and self.path.stat().st_size > 5_000_000:
                    self.path.replace(self.path.with_suffix(".jsonl.1"))
                with self.path.open("a", encoding="utf-8") as stream:
                    for span in spans:
                        stream.write(json.dumps({"trace_id": f"{span.context.trace_id:032x}",
                        "span_id": f"{span.context.span_id:016x}",
                        "parent_span_id": f"{span.parent.span_id:016x}" if span.parent else None,
                        "name": span.name, "start_ns": span.start_time, "end_ns": span.end_time,
                            "status": span.status.status_code.name,
                            "attributes": dict(span.attributes or {})}) + "\n")
            return SpanExportResult.SUCCESS
        except OSError:
            return SpanExportResult.FAILURE  # Telemetry never overrides the business outcome.


def remote_config(environ=None):
    """Where to send spans, if anywhere. Absent configuration means "local only"."""
    env = environ if environ is not None else os.environ
    if env.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return {"endpoint": env["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/"),
                "headers": {}}
    host = env.get("LANGFUSE_HOST", "").rstrip("/")
    public, secret = env.get("LANGFUSE_PUBLIC_KEY"), env.get("LANGFUSE_SECRET_KEY")
    if not (host and public and secret):
        return None
    token = base64.b64encode(f"{public}:{secret}".encode()).decode()
    return {"endpoint": f"{host}/api/public/otel/v1/traces",
            "headers": {"Authorization": f"Basic {token}"}}


class Telemetry:
    def __init__(self, path, environ=None):
        self.provider = TracerProvider(shutdown_on_exit=False)
        self.provider.add_span_processor(SimpleSpanProcessor(LocalExporter(path)))
        self.remote = remote_config(environ)
        if self.remote:
            # Batched on purpose: a slow collector must not add latency to a business read.
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            try:
                self.provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
                    endpoint=self.remote["endpoint"], headers=self.remote["headers"], timeout=5)))
            except Exception:  # noqa: BLE001 - telemetry setup must never break a service
                self.remote = None
        self.tracer = self.provider.get_tracer("personnel.enterprise", "1.0.0")

    @contextmanager
    def span(self, name, **attributes):
        with self.tracer.start_as_current_span(name, attributes=safe_attributes(attributes),
                record_exception=False, set_status_on_exception=False) as span:
            try:
                yield span
            except asyncio.CancelledError:
                span.set_attribute("execution.outcome", "interrupted")
                raise
            except BaseException as exc:
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(Status(StatusCode.ERROR))
                raise

    @contextmanager
    def remote_span(self, name, headers, **attributes):
        """Continue the caller's trace instead of starting a new one.

        Without this the A2A roles would each write their own trace id, the four span files
        would look like four unrelated tasks, and "cross-service" would be a diagram rather
        than a measurement.
        """
        token = trace_context.attach(headers)
        try:
            with self.span(name, **attributes) as span:
                yield span
        finally:
            trace_context.detach(token)

    def node(self, name):
        def decorate(fn):
            @wraps(fn)
            async def call(*args, **kwargs):
                with self.span("node." + name):
                    return await fn(*args, **kwargs)
            return call
        return decorate

    @staticmethod
    def record_usage(span, usage):
        """Token counts when the provider reports them; nothing when it does not."""
        if not isinstance(usage, dict):
            return
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            if type(usage.get(key)) is int:
                span.set_attribute(f"usage.{key}", usage[key])


def read_task_spans(store, task_id):
    trace_ids = {e["detail"]["trace_id"] for e in store.events(task_id)
                 if e["name"] == "TRACE_STARTED"}
    path = store.path.with_suffix(".spans.jsonl")
    result = []
    for candidate in (path.with_suffix(".jsonl.1"), path):
        if not candidate.exists():
            continue
        with candidate.open("rb") as stream:
            # Retention/export rotation is bounded; also bound reads of legacy files.
            stream.seek(max(0, candidate.stat().st_size - 5_100_000))
            if stream.tell():
                stream.readline()
            for line in stream:
                try:
                    value = json.loads(line)
                    if value.get("trace_id") in trace_ids:
                        result.append(value)
                except (ValueError, TypeError):
                    continue
    return sorted(result, key=lambda row: row["start_ns"])[-1000:]
