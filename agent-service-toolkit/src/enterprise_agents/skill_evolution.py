"""Skill evolution produces isolated candidates, never a published skill.

The lifecycle is deliberately boring and has three gates, because "the agent improved its own
instructions" is the sentence this module exists to make impossible:

    propose → evaluate → (human approval) → promote

* `propose` writes outside the skill registry, and stamps the document `status: candidate`.
  The registry refuses any document carrying that marker, so a candidate copied into place by
  hand fails loudly instead of quietly becoming production behaviour.
* `evaluate` reuses the **same** structural validator the registry uses, plus a case set of
  must-contain / must-not-contain assertions. A candidate that would not load cannot pass.
* `promote` refuses without a recorded passing evaluation *and* a named human approver with a
  note. It bumps the patch version and records what it replaced.

No model is involved anywhere in this file: a candidate is text a person wrote or reviewed,
and the gates are file-system facts.
"""
import json
import os
import re
from pathlib import Path

from enterprise_agents.skills import (CANDIDATE_MARKER, VERSION, registry,
                                      validate_document)


class EvolutionError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def skills_root():
    return Path(__file__).parent / "skills"


def candidates_root():
    return Path(os.getenv("ENTERPRISE_SKILL_CANDIDATES",
                          Path(__file__).resolve().parents[2] / ".local" / "skill-candidates"))


def bump(version):
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _spec(skill_id, root):
    specs = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
    found = next((s for s in specs if s["id"] == skill_id), None)
    if found is None:
        raise EvolutionError("SKILL_UNKNOWN", f"unknown skill {skill_id!r}")
    return found


def _stamp_version(text, version):
    """A candidate proposes the *next* version, so its document must state that version.

    Otherwise the document would claim 1.0.0 while the catalog entry says 1.0.1, and the
    structural gate would reject a candidate that is otherwise perfectly fine.
    """
    head, marker, tail = text.partition("## 版本")
    if not marker:
        return text
    body, separator, rest = tail.partition("## ")
    return head + marker + re.sub(r"\d+\.\d+\.\d+", version, body, count=1) + separator + rest


def propose(skill_id, text, author, rationale, root=None, out=None):
    """Write a candidate next to — never inside — the registry."""
    root = root or skills_root()
    out = out or candidates_root()
    if root.resolve() in out.resolve().parents or out.resolve() == root.resolve():
        raise EvolutionError("SKILL_CANDIDATE_NOT_ISOLATED",
                             "candidates must live outside the skill registry directory")
    if not author.strip() or not rationale.strip():
        raise EvolutionError("SKILL_CANDIDATE_UNDOCUMENTED", "author and rationale are required")
    spec = _spec(skill_id, root)
    if CANDIDATE_MARKER not in text:
        text = text.replace("---\n", f"---\n{CANDIDATE_MARKER}\n", 1)
    if CANDIDATE_MARKER not in text:
        raise EvolutionError("SKILL_CANDIDATE_UNMARKED", "candidate needs a front-matter block")
    candidate_version = bump(spec["version"])
    text = _stamp_version(text, candidate_version)
    target = out / skill_id
    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(text, encoding="utf-8")
    proposal = {"skill_id": skill_id, "author": author, "rationale": rationale,
                "base_version": spec["version"], "candidate_version": candidate_version,
                "spec": {**spec, "version": candidate_version}, "status": "candidate"}
    (target / "proposal.json").write_text(json.dumps(proposal, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    return target


def evaluate(candidate, cases):
    """Structural gate plus the caller's own regression cases.

    `cases` are `{"id": ..., "contains": [...], "absent": [...]}`. They assert properties of
    the instructions text, not model behaviour: this is a text gate, and calling it a
    regression suite would overstate it.
    """
    candidate = Path(candidate)
    proposal = json.loads((candidate / "proposal.json").read_text(encoding="utf-8"))
    text = (candidate / "SKILL.md").read_text(encoding="utf-8")
    spec = proposal["spec"]
    checks, failures = [], []

    try:
        # Same validator as the registry, with the candidate marker allowed through.
        validate_document(spec, text, allow_candidate=True)
        checks.append({"id": "structure", "passed": True})
    except ValueError as exc:
        checks.append({"id": "structure", "passed": False, "detail": str(exc)})
        failures.append("structure")

    if not cases:
        checks.append({"id": "cases", "passed": False, "detail": "no regression cases supplied"})
        failures.append("cases")
    for case in cases or []:
        missing = [token for token in case.get("contains", []) if token not in text]
        present = [token for token in case.get("absent", []) if token in text]
        passed = not missing and not present
        checks.append({"id": case["id"], "passed": passed,
                       "missing": missing, "unexpected": present})
        if not passed:
            failures.append(case["id"])

    report = {"skill_id": proposal["skill_id"], "passed": not failures, "checks": checks,
              "failures": failures, "cases": len(cases or [])}
    (candidate / "evaluation.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
    return report


def promote(candidate, approver, note, root=None):
    """Publish only after a passing evaluation **and** a named human approval."""
    candidate = Path(candidate)
    root = root or skills_root()
    if not approver.strip():
        raise EvolutionError("SKILL_EVOLUTION_UNAPPROVED", "a named approver is required")
    if not note.strip():
        raise EvolutionError("SKILL_EVOLUTION_UNREVIEWED", "an approval note is required")
    evaluation = candidate / "evaluation.json"
    if not evaluation.exists():
        raise EvolutionError("SKILL_EVOLUTION_UNEVALUATED", "candidate has no evaluation record")
    report = json.loads(evaluation.read_text(encoding="utf-8"))
    if not report.get("passed"):
        raise EvolutionError("SKILL_EVOLUTION_FAILED", f"evaluation failed: {report.get('failures')}")

    proposal = json.loads((candidate / "proposal.json").read_text(encoding="utf-8"))
    skill_id = proposal["skill_id"]
    spec = _spec(skill_id, root)
    if spec["version"] != proposal["base_version"]:
        # The base moved while the candidate was in review; republishing would silently
        # overwrite someone else's change.
        raise EvolutionError("SKILL_EVOLUTION_STALE",
                             f"base version moved {proposal['base_version']} -> {spec['version']}")

    text = (candidate / "SKILL.md").read_text(encoding="utf-8")
    published = text.replace(CANDIDATE_MARKER + "\n", "", 1)
    new_spec = {**proposal["spec"], "version": proposal["candidate_version"]}
    validate_document(new_spec, published)

    catalog_path = root / "catalog.json"
    specs = json.loads(catalog_path.read_text(encoding="utf-8"))
    for index, entry in enumerate(specs):
        if entry["id"] == skill_id:
            specs[index] = new_spec
    (root / skill_id / "SKILL.md").write_text(published, encoding="utf-8")
    catalog_path.write_text(json.dumps(specs, ensure_ascii=False, indent=2), encoding="utf-8")

    record = {"skill_id": skill_id, "from_version": proposal["base_version"],
              "to_version": new_spec["version"], "approver": approver, "note": note,
              "evaluation": {"passed": report["passed"], "cases": report.get("cases"),
                             "checks": len(report.get("checks") or [])}}
    (candidate / "promotion.json").write_text(json.dumps(record, ensure_ascii=False, indent=2),
                                              encoding="utf-8")
    return {"skill": registry(root)[skill_id], "record": record}
