from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

Business = Literal["material_review", "access_handover", "audit_analysis"]


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business: Business
    request_key: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    material_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    transfer_id: StrictInt | None = Field(default=None, gt=0)
    employee_id: StrictInt | None = Field(default=None, gt=0)
    as_of: date = Field(default_factory=date.today)

    @model_validator(mode="after")
    def check(self):
        if self.as_of > date.today():
            raise ValueError("Future dates are unsupported")
        if self.business == "material_review" and not self.material_id:
            raise ValueError("material_id required")
        if self.business == "access_handover" and not self.transfer_id:
            raise ValueError("transfer_id required")
        if self.business == "audit_analysis" and not self.employee_id:
            raise ValueError("employee_id required")
        # Irrelevant IDs must not silently widen the authority scope.
        if self.business != "material_review" and self.material_id:
            raise ValueError("Unexpected material_id")
        if self.business != "access_handover" and self.transfer_id:
            raise ValueError("Unexpected transfer_id")
        if self.business != "audit_analysis" and self.employee_id:
            raise ValueError("Unexpected employee_id")
        return self


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=1, max_length=500)


class Assessment(BaseModel):
    """Advisory model output, never an authorization or executable tool plan."""
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=1500)
    observations: list[str] = Field(max_length=10)
    uncertainties: list[str] = Field(max_length=10)
    citations: list[Citation] = Field(min_length=1, max_length=8)
    suggested_next_steps: list[str] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def bounded_lines(self):
        if any(not x.strip() or len(x) > 500 for x in
               self.observations + self.uncertainties + self.suggested_next_steps):
            raise ValueError("Unbounded or empty report line")
        return self


class TaskAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictInt = Field(ge=0)
    confirmed: bool = False
    memory_code: str | None = Field(default=None, pattern=r"^[A-Z_]{3,80}$")
