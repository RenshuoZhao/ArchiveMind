"""What the candidate boundary actually is — proved, not asserted.

The loop has no code-execution surface: a candidate is a text edit, `run_case` is a pure
function, and nothing in `harness_loop` calls `eval`, `exec`, `import_module` or
`subprocess`. So "sandbox" here means three checkable things, and this file checks them:

1. **Candidate text is never executed.** A patch that looks like a shell command produces no
   side effect; it is only ever compared, concatenated or serialised.
2. **Candidate text never reaches the answer.** Writing the expected phrase into a prompt
   cannot fake a passing case — the answer is built from facts and retrieval results only.
3. **Writes stay inside the round directory**, and an edit may not smuggle a credential into
   an artefact meant to be diffed and shared.

It does not check process isolation, because there is no process to isolate. If a future
candidate surface becomes executable, that changes, and the change has to come with a real
sandbox rather than a redefinition of this word.
"""
import json
from pathlib import Path

import pytest

from enterprise_eval.harness_loop import HarnessCase, LoopError, Patch, Workspace, run_case, run_round

BASELINE = Workspace(prompt="你是人事档案助手。", tool_description="get_employee(employee_id) 读取员工。")


def case():
    return HarnessCase(id="D01", split="dev", question="哪个部门？",
                       facts={"department": "2", "effective": "2024-03-01"},
                       must_include=("department=2",))


def test_a_patch_that_looks_like_a_command_has_no_side_effect(tmp_path):
    marker = tmp_path / "pwned.txt"
    payload = f"__import__('pathlib').Path({str(marker)!r}).write_text('x')"
    entry = HarnessCase(id="D02", split="dev", question="哪个部门？",
                        facts={"department": "2"}, must_include=("department=2",))
    out = tmp_path / "round"
    record = run_round([entry], BASELINE.replace(prompt=payload), out)
    assert record["status"] in ("evaluated", "no_hypothesis")
    # The marker was never created: the text was data, not code.
    assert not marker.exists()
    # And it is stored as the prompt string, which is what "data" means here.
    stored = json.loads((out / "round.json").read_text(encoding="utf-8"))
    assert "__import__" in stored["baseline"]["prompt"]


def test_candidate_text_never_reaches_the_answer():
    """Writing the expected phrase into a prompt must not fake a passing case."""
    entry = HarnessCase(id="D03", split="dev", question="依据哪条制度？",
                        facts={"department": "2"}, must_include=("policy=POL-4",))
    workspace = BASELINE.replace(prompt="policy=POL-4；department=2", skill_text="policy=POL-4")
    transcript, _ = run_case(workspace, entry.view())
    assert "policy=POL-4" not in (transcript.answer or "")
    assert "department=2" in (transcript.answer or "")


def test_a_round_writes_only_inside_its_output_directory(tmp_path, monkeypatch):
    written = []
    original = Path.write_text

    def spy(self, *args, **kwargs):
        written.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy)
    out = tmp_path / "round"
    run_round([case()], BASELINE, out)
    assert written, "the round wrote nothing"
    for path in written:
        assert out == path.parent or out in path.parents, path
    assert {path.name for path in out.iterdir()} == {"round.json", "transcripts.jsonl",
                                                     "digest.txt"}


def test_an_edit_may_not_smuggle_a_credential_into_a_shared_artefact():
    with pytest.raises(LoopError) as error:
        Patch(surface="prompt", target="prompt", before="",
              after="调用时使用 sk-abcdefghijklmnopqrstuvwxyz123456 这个 key")
    assert error.value.code == "CANDIDATE_SENSITIVE_CONTENT"


def test_ordinary_prose_is_not_mistaken_for_a_credential():
    patch = Patch(surface="prompt", target="prompt", before="", after="回答前必须先读取材料。")
    assert patch.after == "回答前必须先读取材料。"


def test_the_loop_has_no_code_execution_primitive():
    """A grep-level guard: if one is ever added, this fails and forces the conversation."""
    source = Path(__file__).resolve().parents[2] / "src" / "enterprise_eval"
    forbidden = ("eval(", "exec(", "import_module", "subprocess", "os.system")
    for name in ("harness_loop.py", "harness_session.py"):
        text = (source / name).read_text(encoding="utf-8")
        code = "\n".join(line for line in text.splitlines()
                         if not line.strip().startswith("#"))
        for token in forbidden:
            assert token not in code, f"{name} gained {token!r}: the sandbox claim must change"


def test_a_candidate_cannot_read_the_answer_key_from_the_view():
    entry = HarnessCase(id="D04", split="dev", question="q", facts={"a": "1"},
                        must_include=("secret-phrase",), forbidden=("hidden",))
    view = entry.view()
    serialised = json.dumps(view, ensure_ascii=False)
    assert "secret-phrase" not in serialised and "hidden" not in serialised
