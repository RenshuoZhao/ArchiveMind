"""Trace propagation and attribute hygiene: one trace id, and nothing it should not carry."""
import json

import pytest

import trace_context
from enterprise_agents.telemetry import Telemetry, remote_config, safe_attributes

VALID = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def test_a_well_formed_header_is_parsed():
    parsed = trace_context.parse(VALID)
    assert parsed == {"trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
                      "span_id": "00f067aa0ba902b7", "flags": "01"}


@pytest.mark.parametrize("header", [
    None, "", "garbage", "01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    "00-short-00f067aa0ba902b7-01", "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7",
    "00-" + "0" * 32 + "-00f067aa0ba902b7-01", "00-" + "0" * 32 + "-" + "0" * 16 + "-01",
    "00-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz-00f067aa0ba902b7-01",
])
def test_a_malformed_header_is_rejected_rather_than_half_trusted(header):
    assert trace_context.parse(header) is None


def test_injecting_uses_the_current_span(tmp_path):
    telemetry = Telemetry(tmp_path / "spans.jsonl")
    with telemetry.span("root") as root:
        headers = trace_context.inject({"Accept": "application/json"})
        expected = f"{root.get_span_context().trace_id:032x}"
    assert trace_context.parse(headers[trace_context.HEADER])["trace_id"] == expected
    # The caller's own headers survive; injection adds to them, never replaces them.
    assert headers["Accept"] == "application/json"


def test_a_remote_parent_continues_the_same_trace(tmp_path):
    telemetry = Telemetry(tmp_path / "spans.jsonl")
    with telemetry.span("coordinator") as root:
        headers = trace_context.inject()
        with telemetry.remote_span("role.rpc", headers) as child:
            assert child.get_span_context().trace_id == root.get_span_context().trace_id
            assert child.parent is not None
            assert child.parent.span_id == root.get_span_context().span_id


def test_a_malformed_incoming_header_starts_a_new_trace(tmp_path):
    telemetry = Telemetry(tmp_path / "spans.jsonl")
    with telemetry.span("coordinator") as root:
        with telemetry.remote_span("role.rpc", {"traceparent": "garbage"}) as child:
            assert child.get_span_context().trace_id != root.get_span_context().trace_id
            assert child.parent is None


def test_spans_land_in_the_local_file_with_ids_and_no_denied_attributes(tmp_path):
    path = tmp_path / "spans.jsonl"
    telemetry = Telemetry(path)
    with telemetry.span("work", session="secret-token", tool_path="/api/me", ok=True):
        pass
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert row["name"] == "work" and len(row["trace_id"]) == 32 and len(row["span_id"]) == 16
    assert row["attributes"] == {"tool_path": "/api/me", "ok": True}


def test_the_attribute_filter_drops_credentials_and_caps_length():
    cleaned = safe_attributes({"session": "x", "authorization": "y", "cookie": "z",
                               "raw_content": "body", "tool_path": "/a", "n": 3,
                               "long": "a" * 500, "none": None})
    assert cleaned == {"tool_path": "/a", "n": 3, "long": "a" * 200}


def test_usage_is_recorded_only_when_the_provider_reports_integers(tmp_path):
    telemetry = Telemetry(tmp_path / "spans.jsonl")
    with telemetry.span("model.invoke") as span:
        telemetry.record_usage(span, {"input_tokens": 12, "output_tokens": "n/a",
                                      "total_tokens": 12})
    row = json.loads((tmp_path / "spans.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["attributes"]["usage.input_tokens"] == 12
    assert row["attributes"]["usage.total_tokens"] == 12
    assert "usage.output_tokens" not in row["attributes"]


def test_remote_export_is_off_without_configuration():
    assert remote_config({}) is None
    assert remote_config({"LANGFUSE_HOST": "https://cloud.langfuse.com"}) is None
    assert remote_config({"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}) is None


def test_langfuse_configuration_builds_the_otlp_endpoint_and_basic_auth():
    config = remote_config({"LANGFUSE_HOST": "https://cloud.langfuse.com/",
                            "LANGFUSE_PUBLIC_KEY": "pk-lf-1", "LANGFUSE_SECRET_KEY": "sk-lf-1"})
    assert config["endpoint"] == "https://cloud.langfuse.com/api/public/otel/v1/traces"
    assert config["headers"]["Authorization"].startswith("Basic ")


def test_an_explicit_otlp_endpoint_wins_over_langfuse():
    config = remote_config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
                            "LANGFUSE_HOST": "https://cloud.langfuse.com",
                            "LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"})
    assert config == {"endpoint": "http://127.0.0.1:4318", "headers": {}}


def test_telemetry_still_works_when_remote_configuration_is_broken(tmp_path):
    """A bad collector must degrade to local-only, never to a failed business call."""
    telemetry = Telemetry(tmp_path / "spans.jsonl",
                          environ={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1"})
    with telemetry.span("work"):
        pass
    assert (tmp_path / "spans.jsonl").exists()
