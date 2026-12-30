"""Four-part prompt contracts. Templates are trusted, repository-owned artifacts."""
import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

ROOT = Path(__file__).parent / "prompts"


class PromptSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    version: str
    role: str = Field(min_length=5)
    task: str = Field(min_length=5)
    constraints: list[str] = Field(min_length=3)
    output_format: str = Field(min_length=5)

    @property
    def digest(self):
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

    def render(self, schema: dict | None = None):
        result = (f"【角色】\n{self.role}\n\n【任务】\n{self.task}\n\n【约束】\n" +
                  "\n".join(f"{i + 1}. {s}" for i, s in enumerate(self.constraints)) +
                  f"\n\n【输出格式】\n{self.output_format}")
        if schema:
            result += "\nJSON Schema（只返回JSON对象）：\n" + json.dumps(schema, ensure_ascii=False)
        return result


def load_prompt(name: str) -> PromptSpec:
    if name not in {"material_extract", "material_review", "access_handover", "audit_analysis", "archive_query"}:
        raise ValueError("Unknown prompt")
    return PromptSpec.model_validate_json((ROOT / f"{name}.json").read_text(encoding="utf-8"))


def catalog():
    return [{**(p := load_prompt(x.stem)).model_dump(), "sha256": p.digest}
            for x in sorted(ROOT.glob("*.json"))]
