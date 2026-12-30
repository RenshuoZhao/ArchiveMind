"""Untrusted UTF-8 material -> bounded draft. No tools, approval or submission capability."""
from datetime import date
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator
from enterprise_agents.prompts import load_prompt
from enterprise_agents.sensitive import reject_secrets


class MaterialDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    employeeId: StrictInt | None = Field(default=None, gt=0, le=9223372036854775807)
    sourceDepartmentId: StrictInt | None = Field(default=None, gt=0, le=9223372036854775807)
    targetDepartmentId: StrictInt | None = Field(default=None, gt=0, le=9223372036854775807)
    effectiveDate: date | None = None
    reason: str | None = Field(default=None, max_length=500)
    quotes: dict[str, str] = Field(default_factory=dict, max_length=5)

    @model_validator(mode="after")
    def valid_keys(self):
        if set(self.quotes) - {"employeeId", "sourceDepartmentId", "targetDepartmentId", "effectiveDate", "reason"}:
            raise ValueError("Unexpected quote field")
        return self


def validate_extraction(value: dict, content: str) -> MaterialDraft:
    draft = MaterialDraft.model_validate(value)
    for field in ("employeeId", "sourceDepartmentId", "targetDepartmentId", "effectiveDate", "reason"):
        value = getattr(draft, field)
        quote = draft.quotes.get(field)
        if value is not None and (not quote or quote not in content):
            raise ValueError("Extracted field lacks an exact source quote")
    # Substring validation proves the quote exists, not that its interpretation is correct.
    # Identity, source department and business date are checked by backend + human confirmation.
    if any(not quote.strip() or quote not in content for quote in draft.quotes.values()):
        raise ValueError("Quote does not exist in original material")
    return draft


async def extract_material(content: str, model) -> MaterialDraft:
    import json
    reject_secrets(content)
    response = await model.ainvoke([
        SystemMessage(content=load_prompt("material_extract").render(MaterialDraft.model_json_schema())),
        HumanMessage(content=content),
    ], config={"callbacks": []})
    raw = response.content
    reject_secrets(raw)
    if not isinstance(raw, str):
        raise ValueError("Expected JSON text")
    raw = raw.strip()
    if raw.startswith("```json") and raw.endswith("```"): raw = raw[7:-3].strip()
    return validate_extraction(json.loads(raw), content)
