"""Repository-owned skill registry. Business users cannot install executable instructions.

A skill is not a prompt fragment: it is a contract with five things a reviewer must be able
to read without running anything — what it applies to, what it does **not** apply to, what
goes in, what comes out, and which tools it may touch. Those are enforced here rather than
left to prose, because a SKILL.md that silently omits "不适用" is how a skill gets used on
the wrong task.

Candidates produced by `skill_evolution` live outside this directory and carry a
`status: candidate` marker; the registry refuses to load one even if it is copied in by
hand. Publication is a separate, human-approved step.
"""
import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

REQUIRED_SECTIONS = ("适用任务", "不适用", "输入", "输出", "工具范围", "风险与确认", "版本")
# The only tools a skill may claim. Anything else means the contract drifted from the code.
ALLOWED_TOOLS = frozenset({"material", "review-report", "transfer", "employee", "simulated-access",
                           "employment-history", "employment-evidence", "access-audit",
                           "change-reports", "change-conflicts", "policy"})
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
CANDIDATE_MARKER = "status: candidate"


class Skill(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: Literal["material_review", "access_handover", "audit_analysis"]
    label: str
    version: str
    tools: list[str] = Field(min_length=1)
    roles: list[Literal["HR", "ADMIN"]]
    risk: Literal["read_only", "human_confirmed_simulation"]
    applies_to: list[str] = Field(min_length=1)
    not_applies_to: list[str] = Field(min_length=1)
    inputs: list[str] = Field(min_length=1)
    outputs: list[str] = Field(min_length=1)

    @field_validator("version")
    @classmethod
    def semver(cls, value):
        if not VERSION.match(value):
            raise ValueError("version must be MAJOR.MINOR.PATCH")
        return value

    @field_validator("tools")
    @classmethod
    def known_tools(cls, value):
        unknown = sorted(set(value) - ALLOWED_TOOLS)
        if unknown:
            raise ValueError(f"unknown tools: {unknown}")
        return value


def validate_document(spec, text, allow_candidate=False):
    """Structural gate shared by the registry and by candidate evaluation.

    Both paths call this, so a candidate cannot pass evaluation with a document the
    registry would then reject — the two would silently disagree otherwise. The one
    difference is the candidate marker: evaluation must let it through, publication
    must not.
    """
    if CANDIDATE_MARKER in text and not allow_candidate:
        raise ValueError(f"{spec['id']}: a candidate document cannot be published")
    missing = [name for name in REQUIRED_SECTIONS if f"## {name}" not in text]
    if missing:
        raise ValueError(f"{spec['id']}: missing sections {missing}")
    if spec["version"] not in text.split("## 版本", 1)[1]:
        raise ValueError(f"{spec['id']}: version section must state {spec['version']}")
    tools_section = text.split("## 工具范围", 1)[1].split("## ", 1)[0]
    absent = [tool for tool in spec["tools"] if tool not in tools_section]
    if absent:
        raise ValueError(f"{spec['id']}: tools not listed in 工具范围: {absent}")
    return True


def registry(root: Path | None = None):
    root = root or Path(__file__).parent / "skills"
    specs = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
    result = {}
    for value in specs:
        spec = Skill.model_validate(value)
        text = (root / spec.id / "SKILL.md").read_text(encoding="utf-8")
        validate_document(spec.model_dump(), text)
        result[spec.id] = {**spec.model_dump(), "instructions": text,
                           "sha256": hashlib.sha256((spec.model_dump_json() + text).encode()).hexdigest()}
    if len(result) != 3:
        raise ValueError("Expected all three unique business skills")
    return result
