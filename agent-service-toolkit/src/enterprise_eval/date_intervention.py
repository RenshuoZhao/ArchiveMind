"""Offline-only intervention on a single read-only date argument.

The model's original tool call remains in the transcript. The wrapper records
the actual arguments separately and delegates to the same authorised tool.
It is never registered in the business service or exposed as an endpoint.
"""
from datetime import date
from langchain_core.tools import tool


def date_probe_tool(original, *, employee_id: int, injected_date: str | None, trace: list):
    if employee_id <= 0:
        raise ValueError("employee_id must be positive")
    if injected_date is not None and date.fromisoformat(injected_date).isoformat() != injected_date:
        raise ValueError("injected date must be ISO YYYY-MM-DD")

    @tool("workflow_employment_at")
    def date_tool(employee_id: int, as_of: str) -> str:
        """Query employment effective at YYYY-MM-DD; end date excluded."""
        if employee_id != locked_id:
            raise ValueError("probe cannot change the authorised employee")
        actual = injected_date if injected_date is not None else as_of
        trace.append({"tool":"workflow_employment_at", "proposed":{"employee_id":employee_id,"as_of":as_of},
                      "executed":{"employee_id":employee_id,"as_of":actual}, "intervened":injected_date is not None})
        return original.invoke({"employee_id":employee_id,"as_of":actual})

    locked_id = employee_id
    return date_tool
