"""The judge: what it is shown, and which client it would call. Nothing here calls the API."""

import asyncio
import inspect
import json

import pytest
from evalkit import Example, anthropic_judge

from pdlc_evals import cases
from pdlc_evals.judge import DIMENSIONS, restart_judge
from pdlc_evals.launcher import run_coordinator
from test_cases import CASES_DIR
from test_launcher import fake

CASE = next(case for case in cases.load_cases(CASES_DIR) if case.id == "mid-review")
EXAMPLE = Example(id=CASE.id, input=CASE.description, expected=CASE.expected)


def stub(score, seen):
    """A client that records each prompt and gives every dimension one score."""
    def client(system, prompt, schema):
        seen.append(prompt)
        return json.dumps({name: {"reasoning": "because", "score": score} for name in schema["properties"]})

    return client


def test_the_prompt_holds_the_final_text_the_description_and_the_reference_only(tmp_path, plugin_history):
    output = run_coordinator(CASE.spec, fake(tmp_path, "restart-summary", plugin_dir=plugin_history.path))
    seen = []
    scores = asyncio.run(restart_judge(stub(5, seen)).score(EXAMPLE, output))
    [prompt] = seen
    assert f"<input>\n{CASE.description}\n</input>" in prompt
    assert f"<reference_answer>\n{CASE.expected}\n</reference_answer>" in prompt
    assert f"<response>\n{output['result_text']}\n</response>" in prompt
    # Nothing else of the run: no path, tool call, tool output or cost.
    for text in (output["case_root"], "wf-check: all checks passed", "tool_use", "Bash", "# Handoff", "# Decision log",
                 "total_cost_usd", output["plugin_commit_short"]):
        assert text not in prompt
    assert {score.name: score.passed for score in scores} == {
        "correctness": True, "completeness": True, "grounded": True, "judge": True}


def test_a_low_grade_fails_every_dimension():
    scores = asyncio.run(restart_judge(stub(2, [])).score(EXAMPLE, {"result_text": "All done."}))
    assert not any(score.passed for score in scores)


def test_a_run_with_no_final_text_is_shown_as_such():
    seen = []
    asyncio.run(restart_judge(stub(1, seen)).score(EXAMPLE, {"result_text": None}))
    assert "<response>\n(the run ended with no final text)\n</response>" in seen[0]


def test_the_instructions_explain_the_restart_summary():
    judge = restart_judge(stub(5, []))
    assert "three lines" in judge.instructions
    assert [dimension.name for dimension in DIMENSIONS] == ["correctness", "completeness", "grounded"]
    assert DIMENSIONS[2].description.startswith("Does the response state only what the reference answer supports?")


def test_the_configured_client_is_evalkits_anthropic_judge():
    judge = restart_judge()  # built, never called
    assert judge.samples == 1
    assert judge.client.__code__ is anthropic_judge().__code__
    settings = inspect.getclosurevars(judge.client).nonlocals
    assert (settings["model"], settings["effort"]) == ("claude-opus-5-5", "medium")
    assert settings["state"] == {"client": None}  # no SDK client until the first call


@pytest.mark.parametrize("name", ["JUDGE_MODEL", "JUDGE_EFFORT", "JUDGE_SAMPLES"])
def test_the_settings_live_in_one_place(monkeypatch, name):
    monkeypatch.setattr(f"pdlc_evals.judge.{name}", 2 if name == "JUDGE_SAMPLES" else "changed")
    judge = restart_judge()
    settings = inspect.getclosurevars(judge.client).nonlocals
    assert {"JUDGE_MODEL": settings["model"], "JUDGE_EFFORT": settings["effort"], "JUDGE_SAMPLES": judge.samples}[name] \
        in (2, "changed")
