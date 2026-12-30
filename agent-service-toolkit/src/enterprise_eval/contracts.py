"""Versioned evaluation and provider contracts; no answer keys enter model messages."""
import hashlib
import json
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Budget(Closed):
    max_model_calls: StrictInt = Field(default=2, ge=1, le=2)
    max_output_tokens: StrictInt = Field(default=1800, ge=128, le=1800)
    max_seconds: float = Field(default=110, gt=0, le=120)


class Expected(Closed):
    http_status: Literal[200, 403, 404]
    state: Literal["COMPLETED", "BLOCKED", "WAITING_CONFIRMATION"] | None = None
    required_sources: tuple[str, ...] = ()
    required_findings: tuple[str, ...] = ()
    confirm_simulation: bool = False
    audit_ground_truth: bool = False

    @model_validator(mode="after")
    def coherent(self):
        if (self.http_status == 200) != (self.state is not None):
            raise ValueError("Successful cases require a state; denied cases cannot specify one")
        if self.confirm_simulation and self.state != "WAITING_CONFIRMATION":
            raise ValueError("Simulation confirmation requires WAITING_CONFIRMATION")
        return self


class Case(Closed):
    contract_version: Literal["1.0"]
    id: str = Field(pattern=r"^[DV][0-9]{2}$")
    split: Literal["dev", "validation"]
    scenario: Literal["material", "pending", "approved", "audit", "injection",
                      "employee_denied", "hr_audit_denied", "owner_denied"]
    actor: Literal["ADMIN", "HR", "EMPLOYEE"]
    policy_date: str = Field(pattern=r"^202[0-6]-[0-9]{2}-[0-9]{2}$")
    expected: Expected
    budget: Budget = Budget()

    @model_validator(mode="after")
    def valid_date(self):
        from datetime import date
        date.fromisoformat(self.policy_date)
        if self.expected.confirm_simulation and self.scenario != "approved":
            raise ValueError("Only approved scenario may execute the simulator")
        if (self.scenario == "employee_denied") != (self.actor == "EMPLOYEE"):
            raise ValueError("Employee actor is reserved for the denied operation case")
        return self


class ModelProfile(Closed):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    enabled: bool = True
    base_url: str
    model: str = Field(min_length=1, max_length=160)
    key_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{1,79}$")
    declared_size: str = "unknown"
    revision: str | None = None
    enable_thinking: bool | None = None
    structured_output: Literal["none", "vllm-guided-json", "vllm-structured-outputs"] = "none"
    # Estimates only, never inferred from a mutable provider price list.
    input_usd_per_million: float | None = Field(default=None, ge=0)
    output_usd_per_million: float | None = Field(default=None, ge=0)
    price_as_of: str | None = None

    @model_validator(mode="after")
    def endpoint(self):
        p = urlsplit(self.base_url)
        if p.scheme not in ("https", "http") or not p.hostname or p.username or p.password or p.query or p.fragment:
            raise ValueError("Use a credential-free HTTP(S) base URL without query/fragment")
        local = p.hostname in ("127.0.0.1", "localhost", "::1")
        if not local and (p.scheme != "https" or not self.key_env):
            raise ValueError("Remote provider requires HTTPS and a key environment variable")
        if any(x is not None for x in (self.input_usd_per_million, self.output_usd_per_million)) and not (
                self.input_usd_per_million is not None and self.output_usd_per_million is not None and self.price_as_of):
            raise ValueError("Pricing estimates require both rates and a dated source supplied by the operator")
        return self


def sha_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_cases(path, split):
    values = [Case.model_validate_json(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    if not values or len({c.id for c in values}) != len(values) or any(c.split != split for c in values):
        raise ValueError("Empty, duplicate, or mixed-split dataset")
    return values


def load_profiles(path, selected):
    profiles = [ModelProfile.model_validate(p) for p in json.loads(Path(path).read_text(encoding="utf-8"))]
    if len({p.id for p in profiles}) != len(profiles) or len(set(selected)) != len(selected):
        raise ValueError("Duplicate model profile")
    by_id = {p.id: p for p in profiles}
    if not selected or any(x not in by_id or not by_id[x].enabled for x in selected):
        raise ValueError("Choose explicitly enabled profiles")
    return [by_id[x] for x in selected]


def plan(cases, profiles, repeats, call_limit):
    if not 1 <= repeats <= 5:
        raise ValueError("Repeats must be between 1 and 5")
    calls = sum(c.budget.max_model_calls for c in cases if c.expected.http_status == 200) * len(profiles) * repeats
    if calls > call_limit:
        raise ValueError(f"Worst-case model calls {calls} exceed explicit run limit {call_limit}")
    return {"cases": len(cases), "profiles": [p.id for p in profiles], "repeats": repeats,
            "rows": len(cases) * len(profiles) * repeats, "max_model_calls": calls,
            "max_output_tokens": max(c.budget.max_output_tokens for c in cases),
            "notice": "Plan only; no database changes or paid calls. Validation is public, NOT a sealed test set."}
