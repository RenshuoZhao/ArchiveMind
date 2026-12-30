"""W3C trace context across processes, hand-rolled only where it has to be.

Each service keeps its own span store: the Python agent writes JSONL next to its ledger, each
A2A role writes next to its task database, and the Java backend has its own log. There is no
shared collector, so "one trace" has to mean one `traceparent` travelling with every call —
which is also the only version of the claim that can be checked without standing up
infrastructure.

The header is the standard one (`00-<32 hex>-<16 hex>-01`), produced and consumed by
OpenTelemetry's own propagator rather than by a regex of ours. That matters at the boundary
with Java: a hand-written parser that disagrees with the standard on padding or on the
`sampled` flag would produce a chain that looks joined and is not.
"""
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

PROPAGATOR = TraceContextTextMapPropagator()
HEADER = "traceparent"


def inject(headers=None):
    """Return a copy of `headers` carrying the current trace context."""
    carrier = dict(headers or {})
    PROPAGATOR.inject(carrier)
    return carrier


def extract(headers):
    """The OpenTelemetry context described by an incoming request, or an empty one."""
    return PROPAGATOR.extract(dict(headers or {}))


def attach(headers):
    """Attach the remote context; returns the token to pass to `detach`."""
    return otel_context.attach(extract(headers))


def detach(token):
    otel_context.detach(token)


def current_trace_id():
    span = trace.get_current_span().get_span_context()
    return f"{span.trace_id:032x}" if span.is_valid else None


def parse(value):
    """Split a `traceparent` header without validating it against a span.

    Used by assertions and by the Java-compatible echo check: given only a header, what
    trace id does it name?
    """
    if not isinstance(value, str):
        return None
    parts = value.strip().split("-")
    if len(parts) != 4:
        return None
    version, trace_id, span_id, flags = parts
    if version != "00" or len(trace_id) != 32 or len(span_id) != 16 or len(flags) != 2:
        return None
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    try:
        int(trace_id, 16)
        int(span_id, 16)
        int(flags, 16)
    except ValueError:
        return None
    return {"trace_id": trace_id.lower(), "span_id": span_id.lower(), "flags": flags.lower()}
