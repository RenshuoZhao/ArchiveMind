"""Redundant business facts for an offline candidate; no answers or grading rules."""
from copy import deepcopy


def with_department_relations(payload):
    """Leave original facts/sources intact; expand only handover department IDs.

    This candidate is not enabled in the business runtime. All values come from
    the authorized input, never from an evaluation answer key.
    """
    result = deepcopy(payload)
    facts = result["facts"]
    if "department_relations" in facts:
        raise ValueError("Department relations already present")
    if "transfer" not in facts or "employee" not in facts:
        return result
    transfer, employee = facts["transfer"], facts["employee"]
    current, source, target = (employee["departmentId"], transfer["sourceDepartmentId"],
                               transfer["targetDepartmentId"])
    if any(type(value) is not int for value in (current, source, target)):
        raise ValueError("Department IDs must be explicit integers")
    facts["department_relations"] = {
        "current_department_id": current,
        "transfer_source_department_id": source,
        "transfer_target_department_id": target,
        "current_matches_transfer_source": current == source,
        "current_matches_transfer_target": current == target,
        "field_paths": {"current": "employee.departmentId",
                        "source": "transfer.sourceDepartmentId",
                        "target": "transfer.targetDepartmentId"},
    }
    return result
