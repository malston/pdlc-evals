"""The file for grading by hand, written from a run the fake claude made."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from evalkit import RunResult
from pdlc_evals import grading
from test_restart import evalkit_run  # noqa: F401  (a fixture)


@pytest.fixture
def run_folder(tmp_path, evalkit_run):  # noqa: F811
    evalkit_run("restart-summary", "--tag", "mid-review", "--tag", "waiting-on-owner", "--trials", "1")
    [folder] = (tmp_path / "runs" / "coordinator-restart").iterdir()
    return folder


def test_one_line_per_result_with_every_label_null(run_folder, capsys):
    assert grading.main([str(run_folder)]) == 0
    path = run_folder / "grading.jsonl"
    assert capsys.readouterr().out == f"{path}: 2 summaries to grade\n"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    results = RunResult.load(run_folder).results
    assert rows == [
        {"id": result.example.id, "trial": 1, "transcript": result.output["transcript"],
         "input": result.example.input, "output": result.output["result_text"],
         "reference": result.example.expected, "correctness": None, "completeness": None, "grounded": None}
        for result in results
    ]
    assert [row["id"] for row in rows] == ["mid-review", "waiting-on-owner"]
    assert rows[0]["output"].startswith("Task 4, due dates")


def test_five_trials_give_five_rows_that_name_their_own_transcript(tmp_path, evalkit_run):  # noqa: F811
    evalkit_run("restart-summary", "--tag", "mid-review")
    [folder] = (tmp_path / "runs" / "coordinator-restart").iterdir()
    assert grading.main([str(folder)]) == 0
    rows = [json.loads(line) for line in (folder / "grading.jsonl").read_text().splitlines()]
    transcripts = tmp_path / "work" / "transcripts"
    assert [(row["id"], row["trial"], row["transcript"]) for row in rows] == [
        ("mid-review", number, str(transcripts / f"mid-review-{number}.jsonl")) for number in range(1, 6)]


def test_text_is_written_as_it_reads(run_folder):
    results = run_folder / "results.jsonl"
    rows = [json.loads(line) for line in results.read_text().splitlines()]
    rows[0]["output"]["result_text"] = "Caf\u00e9 \u2713"
    results.write_text("".join(json.dumps(row) + "\n" for row in rows))
    grading.main([str(run_folder)])
    assert '"output": "Caf\u00e9 \u2713"' in (run_folder / "grading.jsonl").read_text(encoding="utf-8")


def test_labels_already_filled_in_are_never_overwritten(run_folder, capsys):
    (run_folder / "grading.jsonl").write_text("labels set by hand\n")
    assert grading.main([str(run_folder)]) == 2
    assert "already exists" in capsys.readouterr().err
    assert (run_folder / "grading.jsonl").read_text() == "labels set by hand\n"


def test_a_case_whose_task_failed_has_no_output(run_folder):
    results = run_folder / "results.jsonl"
    rows = [json.loads(line) for line in results.read_text().splitlines()]
    rows[0].update(output=None, error="FatalTaskError: x")
    results.write_text("".join(json.dumps(row) + "\n" for row in rows))
    grading.main([str(run_folder)])
    first = json.loads((run_folder / "grading.jsonl").read_text().splitlines()[0])
    assert first["output"] is None and first["transcript"] is None and first["correctness"] is None


def test_a_folder_that_is_not_a_run_is_a_usage_error(tmp_path):
    done = subprocess.run([sys.executable, "-m", "pdlc_evals.grading", str(tmp_path)], capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr == f"grading: error: {tmp_path} is not a saved evalkit run (missing run.json)\n"


def test_a_new_shell_without_the_work_folder_variable_still_finds_the_transcripts(run_folder, tmp_path, plugin_history):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = {name: value for name, value in os.environ.items() if name != "PDLC_EVALS_WORK_DIR"}
    env["PDLC_PLUGIN_DIR"] = str(plugin_history.path)

    def new_shell(module):
        return subprocess.run([sys.executable, "-m", module, str(run_folder)], cwd=elsewhere, env=env, capture_output=True, text=True)

    assert new_shell("pdlc_evals.grading").returncode == 0
    path = run_folder / "grading.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert all(Path(row["transcript"]).is_file() for row in rows)
    path.write_text("".join(json.dumps({**row, "correctness": "pass", "completeness": "pass", "grounded": "pass"}) + "\n" for row in rows))
    # Free: prints each prompt, which holds the evidence read from the transcripts.
    done = new_shell("pdlc_evals.judge_check")
    assert (done.returncode, done.stderr) == (0, "")
    assert "summaries: 2" in done.stdout and "<tool_calls>" in done.stdout
