import json
import pytest
from langchain_core.tools import tool
from enterprise_eval.date_intervention import date_probe_tool


@tool
def source(employee_id: int, as_of: str) -> str:
    """Return supplied input for the isolated probe."""
    return json.dumps({"employee_id":employee_id, "as_of":as_of})


def test_intervention_keeps_proposal_and_calls_real_delegate_with_corrected_date():
    trace = []
    wrapped = date_probe_tool(source, employee_id=1, injected_date="2023-05-01", trace=trace)
    result = json.loads(wrapped.invoke({"employee_id":1, "as_of":"2025-05-01"}))
    assert result["as_of"] == "2023-05-01"
    assert trace[0]["proposed"]["as_of"] == "2025-05-01"
    assert trace[0]["executed"]["as_of"] == "2023-05-01" and trace[0]["intervened"]


def test_probe_never_changes_identity_or_allows_invalid_injection():
    with pytest.raises(ValueError):
        date_probe_tool(source, employee_id=1, injected_date="not-a-date", trace=[])
    wrapped = date_probe_tool(source, employee_id=1, injected_date=None, trace=[])
    with pytest.raises(ValueError):
        wrapped.invoke({"employee_id":2, "as_of":"2023-05-01"})
