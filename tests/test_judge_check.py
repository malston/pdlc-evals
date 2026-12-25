"""The judge check, on a run the fake claude made and on made-up summaries. Nothing here calls the API."""

import json
import re
import shutil
import subprocess
import sys

import pytest
from evalkit import RunResult

from pdlc_evals import cases, grading, judge_check
from test_cases import CASES_DIR
from test_restart import evalkit_run, judge_setup, remove_sdk  # noqa: F401  (two fixtures)

PASSES = {"correctness": "pass", "completeness": "pass", "grounded": "pass"}
EVIDENCE = {"run_date": "2026-10-07 09:00", "opening_message": "go", "steps": []}
MISTAKE = {"dimension": "grounded", "text": "names a branch\nthat is not there"}


@pytest.fixture
def repo(tmp_path):
    """A folder with this repo's cases, for a test to change and for the check to save under."""
    shutil.copytree(CASES_DIR, tmp_path / "cases")
    return tmp_path


@pytest.fixture(scope="module")
def first_run(tmp_path_factory):
    """Where the first test to need the saved run keeps a copy, for the tests after it."""
    return tmp_path_factory.mktemp("first-run") / "run"


@pytest.fixture
def run_folder(repo, evalkit_run, first_run, capsys):  # noqa: F811
    """A saved run of two trials of mid-review, each graded pass in every dimension."""
    if not first_run.exists():
        evalkit_run("restart-summary", "--tag", "mid-review", "--trials", "2")
        [folder] = (repo / "runs" / "coordinator-restart").iterdir()
        grading.main([str(folder)])
        change_rows(folder / "grading.jsonl", lambda rows: [row.update(PASSES) for row in rows])
        capsys.readouterr()
        shutil.copytree(folder, first_run)
    return shutil.copytree(first_run, repo / "saved-run")


def change_rows(path, change):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    change(rows)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def made_up(id, output="Task 4 is in review.", **changes):
    return {"id": id, "state": "mid-review", "output": output, "evidence": EVIDENCE, **PASSES, "mistake": None, **changes}


def summaries_file(repo, *entries):
    path = repo / "summaries.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


class Judge:
    """A stub client. It gives 5 out of 5, but for a response that holds a key of answers, what that key says:
    {dimension: score}, or an error to raise."""

    def __init__(self, answers=()):
        self.answers = dict(answers)
        self.calls = []

    def __call__(self, system, prompt, schema):
        self.calls.append((system, prompt))
        response = prompt.partition("<response>")[2].partition("</response>")[0]
        scores = next((answer for text, answer in self.answers.items() if text in response), {})
        if isinstance(scores, Exception):
            raise scores
        return json.dumps({name: {"reasoning": f"why {name}\nis so", "score": scores.get(name, 5)}
                           for name in schema["properties"]})


@pytest.fixture
def check(repo, capsys):
    """check(*args, judge=None): the exit code, stdout and stderr of the command."""
    def run(*args, judge=None):
        code = judge_check.main([str(arg) for arg in args], client=judge, repo=repo)
        return (code, *capsys.readouterr())

    return run


# ---- the free mode -----------------------------------------------------------


def test_the_free_mode_prints_what_the_judge_would_get_and_calls_nothing(
        repo, run_folder, judge_setup, check):  # noqa: F811
    texts = {"mid-review-1": "Trial 1.", "mid-review-2": "The second trial.", "mid-review-a": "A made-up summary."}
    change_rows(run_folder / "results.jsonl",
                lambda rows: [row["output"].update(result_text=texts[f"mid-review-{row['trial']}"]) for row in rows])
    args = run_folder, "--summaries", summaries_file(repo, made_up("mid-review-a", texts["mid-review-a"]))
    judge = Judge()
    # judge_setup sets a key, and its anthropic module fails the test on import.
    code, out, err = check(*args, judge=judge)
    assert (code, err, judge.calls) == (0, "", [])
    assert not (repo / "runs" / "judge-check").exists()
    assert out.endswith("\nsummaries: 3\njudge calls a paid check (--paid) would make: 3\n")
    printed = re.findall(r"^===== (\S+): (\d+) characters =====\n--- system prompt ---\n(.*?)\n--- prompt ---\n(.*?)\n\n"
                         r"(?====== |summaries: )", out, re.M | re.S)
    assert [name for name, *_ in printed] == list(texts)
    for name, size, system, prompt in printed:
        assert int(size) == len(system) + len(prompt)
        assert f"<response>\n{texts[name]}\n</response>" in prompt

    # The same check, paid: the judge gets each printed prompt once. evalkit runs several at once, so in any order.
    check(*args, "--paid", judge=judge)
    assert sorted(judge.calls) == sorted((system, prompt) for _, _, system, prompt in printed)


def test_each_sample_of_a_summary_is_a_call_of_its_own(repo, check, monkeypatch):
    monkeypatch.setattr("pdlc_evals.judge.JUDGE_SAMPLES", 2)
    args = "--summaries", summaries_file(repo, made_up("a", "Text a."), made_up("b", "Text b."), made_up("c", "Text c."))
    judge = Judge()
    assert check(*args, judge=judge)[1].endswith("\nsummaries: 3\njudge calls a paid check (--paid) would make: 6\n")
    assert judge.calls == []
    assert check(*args, "--paid", judge=judge)[1].startswith("summaries: 3\njudge calls: 6\n")
    texts = [prompt.partition("<response>\n")[2].partition("\n</response>")[0] for _, prompt in judge.calls]
    assert sorted(texts) == ["Text a.", "Text a.", "Text b.", "Text b.", "Text c.", "Text c."]


def test_the_free_mode_needs_no_key_and_no_sdk(repo):
    done = subprocess.run([sys.executable, "-m", "pdlc_evals.judge_check", "--summaries",
                           summaries_file(repo, made_up("a"))], capture_output=True, text=True, env={})
    assert (done.returncode, done.stderr) == (0, "")
    assert "<response>\nTask 4 is in review.\n</response>" in done.stdout


def test_the_reference_and_the_description_are_the_cases_as_they_are_now(repo, run_folder, check):
    state = repo / "cases" / "restart" / "mid-review"
    (state / "expected.md").write_text("A reworded reference.")
    about = json.loads((state / "case.json").read_text())
    (state / "case.json").write_text(json.dumps({**about, "description": "A reworded description."}))
    _, out, _ = check(run_folder, "--summaries", summaries_file(repo, made_up("a")))
    assert out.count("<reference_answer>\nA reworded reference.\n</reference_answer>") == 3
    assert out.count("<input>\nA reworded description.\n</input>") == 3


def test_the_judge_gets_the_whole_output_and_the_evidence(repo, run_folder, check, monkeypatch):
    # Today's judge shows only the final text; this one shows all it was given.
    monkeypatch.setattr("pdlc_evals.judge.final_text", json.dumps)
    _, out, _ = check(run_folder, "--summaries", summaries_file(repo, made_up("a")))
    saved = [json.loads(line)["output"] for line in (run_folder / "results.jsonl").read_text().splitlines()]
    assert [json.loads(response) for response in re.findall(r"^<response>\n(.+)\n</response>$", out, re.M)] == [
        *saved, {"result_text": "Task 4 is in review.", "evidence": EVIDENCE}]


def test_a_trial_that_ended_as_an_error_is_skipped_and_counted(run_folder, check):
    change_rows(run_folder / "results.jsonl", lambda rows: rows[0].update(output=None, error="FatalTaskError: x"))
    # It leaves nothing to grade, so its grades stay null.
    change_rows(run_folder / "grading.jsonl", lambda rows: rows[0].update(dict.fromkeys(PASSES)))
    code, out, _ = check(run_folder)
    assert code == 0 and "===== mid-review-1" not in out
    assert out.endswith("\nsummaries: 1\nskipped, trials that ended as an error: 1\n"
                        "judge calls a paid check (--paid) would make: 1\n")


# ---- setup errors ------------------------------------------------------------


def refusal(check, *args):
    """The one message of a check that ends before any call, paid or not."""
    judge = Judge()
    free, paid = check(*args, judge=judge), check(*args, "--paid", judge=judge)
    assert free == paid and free[:2] == (2, "") and judge.calls == []
    [line] = free[2].splitlines()
    return line.removeprefix("judge_check: error: ")


@pytest.mark.parametrize("name, change, message", [
    ("grading.jsonl", lambda rows: rows[1].update(grounded=None), 'mid-review-2: grounded is null, not "pass" or "fail"'),
    ("grading.jsonl", lambda rows: rows[1].update(grounded="Pass"), 'mid-review-2: grounded is "Pass", not "pass" or "fail"'),
    ("grading.jsonl", lambda rows: rows.pop(), "mid-review-2 is in results.jsonl but not in grading.jsonl"),
    ("results.jsonl", lambda rows: rows.pop(), "mid-review-2 is in grading.jsonl but not in results.jsonl"),
    ("grading.jsonl", lambda rows: rows[1].update(trial=1), "mid-review-1 appears twice in {path}"),
    ("results.jsonl", lambda rows: rows[1].update(trial=1), "mid-review-1 appears twice in {path}"),
    ("grading.jsonl", lambda rows: rows[1].pop("trial"), "{path}: line 2 is not a row of grading.jsonl"),
])
def test_a_run_whose_grading_does_not_fit_is_refused(run_folder, check, name, change, message):
    change_rows(run_folder / name, change)
    assert refusal(check, run_folder) == message.format(path=run_folder / name)


@pytest.mark.parametrize("name, where", [
    ("results.jsonl", "{path}: line 2 is not JSON"),
    ("grading.jsonl", "{path}: line 2 is not a row of grading.jsonl"),
    ("run.json", "{path} is not JSON"),
])
def test_a_file_of_a_run_that_was_cut_short_is_named(run_folder, check, name, where):
    path = run_folder / name
    path.write_text(path.read_text(encoding="utf-8").rstrip()[:-20], encoding="utf-8")
    assert refusal(check, run_folder).startswith(where.format(path=path))


def test_a_run_without_grading_or_of_an_unknown_state_is_refused(repo, run_folder, check):
    assert refusal(check, repo) == f"{repo} is not a saved evalkit run (missing run.json)"
    shutil.rmtree(repo / "cases" / "restart" / "mid-review")
    assert refusal(check, run_folder) == "mid-review-1: unknown state 'mid-review'"
    (run_folder / "grading.jsonl").unlink()
    assert refusal(check, run_folder) == \
        f"{run_folder} has no grading.jsonl; write it with python -m pdlc_evals.grading, and grade it"


@pytest.mark.parametrize("change, message", [
    ({"completeness": None}, 'a: completeness is null, not "pass" or "fail"'),
    ({"completeness": ["pass"]}, 'a: completeness is ["pass"], not "pass" or "fail"'),
    ({"state": "on-holiday"}, "a: unknown state 'on-holiday'"),
    ({"id": "b"}, "Duplicate example id 'b' at positions 0 and 1"),
    ({"evidence": None}, "{path}: entry 2: evidence is missing or of the wrong type"),
    ({"output": 7}, "{path}: entry 2: output is missing or of the wrong type"),
    ({"mistake": MISTAKE}, "a: its mistake needs a text and a dimension that is graded fail"),
    ({"grounded": "fail", "mistake": {"dimension": "grounded"}},
     "a: its mistake needs a text and a dimension that is graded fail"),
])
def test_a_made_up_summary_that_is_not_valid_is_refused(repo, check, change, message):
    path = summaries_file(repo, made_up("b"), {**made_up("a"), **change})
    assert refusal(check, "--summaries", path) == message.format(path=path)


def test_a_made_up_summary_must_say_whether_it_has_a_planted_mistake(repo, check):
    entry = made_up("a")
    del entry["mistake"]
    path = summaries_file(repo, entry)
    assert refusal(check, "--summaries", path) == f"{path}: entry 1: mistake is missing or of the wrong type"


@pytest.mark.parametrize("content", [b'[{"id": "a",', b'["\xff"]'])
def test_a_summaries_file_that_is_not_json_is_named(repo, check, content):
    path = repo / "summaries.json"
    path.write_bytes(content)
    assert refusal(check, "--summaries", path).startswith(f"{path} is not JSON: ")


def test_a_file_that_is_no_list_of_summaries_is_refused(repo, run_folder, check):
    same_id = summaries_file(repo, made_up("mid-review-1"))
    assert "Duplicate example id 'mid-review-1'" in refusal(check, run_folder, "--summaries", same_id)
    path = summaries_file(repo, "a")
    assert refusal(check, "--summaries", path) == f"{path} is not a JSON list of objects"
    path.unlink()
    assert "No such file" in refusal(check, "--summaries", path)


def test_a_check_of_nothing_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as stopped:
        judge_check.main([])
    assert stopped.value.code == 2
    assert "give a run folder, --summaries, or both" in capsys.readouterr().err


@pytest.mark.parametrize("remove, missing", [
    (remove_sdk, "the anthropic SDK is not installed; run with --extra live"),
    (lambda monkeypatch: monkeypatch.delenv("ANTHROPIC_API_KEY"), "ANTHROPIC_API_KEY is not set in this shell"),
])
def test_a_paid_check_looks_for_the_key_and_the_sdk_first(
        repo, judge_setup, monkeypatch, check, remove, missing):  # noqa: F811
    remove(monkeypatch)
    assert check("--summaries", summaries_file(repo, made_up("a")), "--paid") == \
        (2, "", f"judge_check: error: the judge cannot run: {missing}\n")
    assert not (repo / "runs").exists()


# ---- the paid check, with a stub for the judge's model -----------------------


def test_a_judge_that_agrees_with_every_grade(repo, check):
    path = summaries_file(repo, made_up("a"), made_up("b"))
    code, out, err = check("--summaries", path, "--paid", judge=Judge())
    [saved] = (repo / "runs" / "judge-check").iterdir()
    assert (code, err) == (0, "")
    assert out == f"""summaries: 2
judge calls: 2

agreement with the grades:
  correctness: 2 of 2
  completeness: 2 of 2
  grounded: 2 of 2

saved: {saved}
"""
    first, _ = RunResult.load(saved)
    assert first.example.metadata == {"grades": PASSES, "mistake": None} and first.output["evidence"] == EVIDENCE


def test_a_saved_check_says_which_judge_it_ran(repo, check, monkeypatch):
    monkeypatch.setattr("pdlc_evals.judge.JUDGE_MODEL", "another-model")
    monkeypatch.setattr("pdlc_evals.judge.JUDGE_EFFORT", "low")
    monkeypatch.setattr("pdlc_evals.judge.INSTRUCTIONS", "Other instructions.")
    judge = Judge()
    check("--summaries", summaries_file(repo, made_up("a")), "--paid", judge=judge)
    [saved] = (repo / "runs" / "judge-check").iterdir()
    settings = json.loads((saved / "run.json").read_text(encoding="utf-8"))["config"]["judge"]
    assert (settings["model"], settings["effort"], settings["instructions"]) == ("another-model", "low", "Other instructions.")
    assert [dimension["name"] for dimension in settings["dimensions"]] == list(PASSES)
    # Every text of a dimension is there as the judge got it.
    [(_, prompt)] = judge.calls
    for dimension in settings["dimensions"]:
        anchors = "\n".join(f"- {point}: {text}" for point, text in dimension["anchors"].items())
        assert f"## {dimension['name']}\n{dimension['description']}\n{anchors}" in prompt


def test_a_check_that_cannot_be_saved_still_shows_its_comparison(repo, check):
    (repo / "runs").write_text("a file where the folder should go")
    code, out, err = check("--summaries", summaries_file(repo, made_up("a")), "--paid", judge=Judge())
    assert code == 1 and out.endswith("\nagreement with the grades:\n  correctness: 1 of 1\n  completeness: 1 of 1\n"
                                      "  grounded: 1 of 1\n")
    [line] = err.splitlines()
    assert line.startswith("judge_check: error: the scores above could not be saved: ") and str(repo / "runs") in line


def test_agreements_disagreements_and_errors_are_counted_apart(repo, run_folder, check):
    change_rows(run_folder / "results.jsonl",
                lambda rows: [row["output"].update(result_text=f"Trial {row['trial']}.") for row in rows])
    change_rows(run_folder / "grading.jsonl", lambda rows: rows[0].update(completeness="fail"))
    summaries = summaries_file(repo, made_up("a", "Made-up.", completeness="fail"))
    judge = Judge({"Trial 1.": {"grounded": 3}, "Trial 2.": RuntimeError("busy"),
                   "Made-up.": {"completeness": 1, "correctness": 2}})
    args = run_folder, "--summaries", summaries, "--paid"
    disagreements = """
agreement with the grades:
  correctness: 1 of 2
  completeness: 1 of 2
  grounded: 1 of 2

disagreements: 3
  mid-review-1, completeness: grade fail, judge pass: why completeness is so
  mid-review-1, grounded: grade pass, judge fail: why grounded is so
  a, correctness: grade pass, judge fail: why correctness is so
"""
    code, out, err = check(*args, judge=judge)
    assert (code, err) == (1, "")
    assert disagreements + """
errors, counted neither as agreement nor as disagreement: 1
  mid-review-2: judge failed: RuntimeError: busy

saved: """ in out
    # Without the failed call the same disagreements give exit code 0.
    judge.answers["Trial 2."] = {}
    code, out, _ = check(*args, judge=judge)
    assert code == 0 and "grounded: 2 of 3" in out and "errors" not in out


def test_a_mistake_is_caught_only_in_its_own_dimension(repo, check):
    summaries = summaries_file(repo, *(made_up(id, f"Text {id}.", grounded="fail", mistake=MISTAKE) for id in "abc"),
                               made_up("d"))
    judge = Judge({"Text a.": {"grounded": 1}, "Text b.": {"correctness": 1}, "Text c.": RuntimeError("busy")})
    code, out, _ = check("--summaries", summaries, "--paid", judge=judge)
    assert code == 1
    assert """
planted mistakes the judge caught: 1 of 2
  a, grounded: caught: names a branch that is not there
  b, grounded: missed: names a branch that is not there

errors""" in out


def test_the_number_of_calls_is_printed_before_the_first(repo, check, capsys):
    printed = []

    def judge(system, prompt, schema):
        printed.append(capsys.readouterr().out)
        return Judge()(system, prompt, schema)

    check("--summaries", summaries_file(repo, made_up("a"), made_up("b")), "--paid", judge=judge)
    assert printed == ["summaries: 2\njudge calls: 2\n", ""]


# ---- the made-up summaries in cases/judge/ -----------------------------------


def test_the_made_up_summaries_of_this_repo_are_valid():
    states = {case.id: case for case in cases.load_cases(CASES_DIR)}
    # The loader refuses an unknown state, a grade that is not pass or fail, and a mistake in no failed dimension.
    found = judge_check.made_up_summaries(CASES_DIR / "judge" / "summaries.json", states)
    names = [example.id for example, _ in found]
    assert names and len(set(names)) == len(names)
    # No id can be a trial's, so the file goes with any saved run.
    assert not [name for name in names if re.fullmatch(rf"({'|'.join(states)})-\d+", name)]
