"""Compare the judge with summaries that already have grades. Starts no coordinator.

    uv run python -m pdlc_evals.judge_check runs/coordinator-restart/<run id>
    uv run python -m pdlc_evals.judge_check --summaries cases/judge/summaries.json
    uv run --extra live python -m pdlc_evals.judge_check runs/coordinator-restart/<run id> --paid

The summaries come from a saved run whose grading.jsonl is filled in, from a
JSON list of made-up summaries, or from both. The case's description and the
reference answer always come from cases/restart/<state>/ as it is now, so a
change of expected.md shows here. The coordinator's role comes from the plugin
checkout, so PDLC_PLUGIN_DIR must be set.

Without --paid it prints each prompt the judge would get, and calls no API.
With --paid it makes one judge call per summary, prints where the judge and the
grades disagree, and saves the scores under runs/judge-check/. The exit code is
1 when a call failed or the scores could not be saved, and 2 when the setup or
a file is wrong.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from evalkit import Dataset, Example, JudgeClient, LLMJudge, Runner, RunResult
from evalkit.judge import SYSTEM_PROMPT

from .cases import RestartCase, load_cases
from .judge import DIMENSIONS, judge_settings, restart_judge, setup_problems

REPO = Path(__file__).resolve().parents[2]

# What a made-up summary holds besides its grades.
ENTRY = {"id": str, "state": str, "output": str, "evidence": dict, "mistake": (dict, type(None))}


def _example(name: str, state: str, grades: dict, cases: dict[str, RestartCase], mistake: dict | None = None) -> Example:
    """The judge's input and reference for one summary, with its grades and planted mistake as metadata."""
    if state not in cases:
        raise ValueError(f"{name}: unknown state {state!r}")
    for dimension in DIMENSIONS:
        grade = grades.get(dimension.name)
        if grade not in ("pass", "fail"):
            raise ValueError(f'{name}: {dimension.name} is {json.dumps(grade)}, not "pass" or "fail"')
    return Example(name, cases[state].description, cases[state].expected,
                   metadata={"grades": {d.name: grades[d.name] for d in DIMENSIONS}, "mistake": mistake})


def _by_trial(rows: Iterable[tuple[str, Any]], path: Path) -> dict[str, Any]:
    found = {}
    for name, row in rows:
        if name in found:
            raise ValueError(f"{name} appears twice in {path}")
        found[name] = row
    return found


def _grading_rows(path: Path) -> Iterator[tuple[str, dict]]:
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            try:
                row = json.loads(line)
                name = f"{row['id']}-{row['trial']}"
            except (ValueError, KeyError, TypeError):
                raise ValueError(f"{path}: line {number} is not a row of grading.jsonl") from None
            yield name, row


def _load_run(folder: Path) -> RunResult:
    """RunResult.load(folder), with an error that names the file, and the line, that is not JSON."""
    try:
        return RunResult.load(folder)
    except json.JSONDecodeError as exc:
        path = folder / "results.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        where = f"{path}: line {lines.index(exc.doc) + 1}" if exc.doc in lines else folder / "run.json"
        raise ValueError(f"{where} is not JSON: {exc}") from None


def saved_summaries(folder: Path, cases: dict[str, RestartCase]) -> tuple[list[tuple[Example, Any]], int]:
    """(example, output) for each trial of a graded run, and how many trials ended as an error."""
    path = folder / "grading.jsonl"
    results = _by_trial(((f"{r.example.id}-{r.trial}", r) for r in _load_run(folder)), folder / "results.jsonl")
    if not path.exists():
        raise ValueError(f"{folder} has no grading.jsonl; write it with python -m pdlc_evals.grading, and grade it")
    grades = _by_trial(_grading_rows(path), path)
    for name in [*results, *grades]:
        if name not in grades:
            raise ValueError(f"{name} is in results.jsonl but not in grading.jsonl")
        if name not in results:
            raise ValueError(f"{name} is in grading.jsonl but not in results.jsonl")
    found = [(_example(name, result.example.id, grades[name], cases), result.output)
             for name, result in results.items() if result.error is None]
    return found, len(results) - len(found)


def made_up_summaries(path: Path, cases: dict[str, RestartCase]) -> list[tuple[Example, Any]]:
    """(example, output) for each entry of a JSON list, the output shaped like a trial's, with the evidence beside it."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path} is not JSON: {exc}") from None
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError(f"{path} is not a JSON list of objects")
    found = []
    for number, entry in enumerate(entries, 1):
        for key, kind in ENTRY.items():
            if not isinstance(entry.get(key, ...), kind):
                raise ValueError(f"{path}: entry {number}: {key} is missing or of the wrong type")
        example = _example(entry["id"], entry["state"], entry, cases, entry["mistake"])
        failed = [name for name, grade in example.metadata["grades"].items() if grade == "fail"]
        mistake = entry["mistake"]
        if mistake is not None and not (mistake.get("dimension") in failed and isinstance(mistake.get("text"), str)):
            raise ValueError(f"{entry['id']}: its mistake needs a text and a dimension that is graded fail")
        found.append((example, {"result_text": entry["output"], "evidence": entry["evidence"]}))
    return found


def report(result: RunResult) -> str:
    """The judge's verdicts beside the grades. A summary whose judge call failed counts only as an error."""
    errors, disagreements, mistakes = [], [], []
    agreed, judged, n_caught = Counter(), 0, 0
    for row in result:
        grades, mistake = row.example.metadata["grades"], row.example.metadata["mistake"]
        error = next((score.error for score in row.scores.values() if score.error), None)
        if error:
            errors.append(f"{row.example.id}: {error}")
            continue
        judged += 1
        for name, grade in grades.items():
            verdict = "pass" if row.scores[name].passed else "fail"
            agreed[name] += verdict == grade
            if verdict != grade:
                disagreements.append(f"{row.example.id}, {name}: grade {grade}, judge {verdict}: {row.scores[name].reason}")
        if mistake:
            caught = not row.scores[mistake["dimension"]].passed
            n_caught += caught
            mistakes.append(f"{row.example.id}, {mistake['dimension']}: {'caught' if caught else 'missed'}: {mistake['text']}")
    sections = [
        ("agreement with the grades:", [f"{d.name}: {agreed[d.name]} of {judged}" for d in DIMENSIONS]),
        (f"disagreements: {len(disagreements)}", disagreements),
        (f"planted mistakes the judge caught: {n_caught} of {len(mistakes)}", mistakes),
        (f"errors, counted neither as agreement nor as disagreement: {len(errors)}", errors),
    ]
    # One line each, however many a reason has.
    return "\n".join("\n".join(["", title, *("  " + " ".join(line.split()) for line in lines)])
                     for title, lines in sections if lines)


def _prompt(judge: LLMJudge, example: Example, output: Any) -> str:
    try:
        return judge.build_prompt(example, output)
    except (ValueError, OSError) as exc:
        raise ValueError(f"{example.id}: {exc}") from None


def main(argv: list[str] | None = None, *, client: JudgeClient | None = None, repo: Path = REPO) -> int:
    """client and repo are for offline tests; a real check leaves both out."""
    parser = argparse.ArgumentParser(prog="judge_check", description="Compare the judge with graded summaries.")
    parser.add_argument("run_dir", type=Path, nargs="?", help="a saved run folder whose grading.jsonl is filled in")
    parser.add_argument("--summaries", type=Path, metavar="FILE", help="a JSON list of made-up summaries")
    parser.add_argument("--paid", action="store_true", help="call the judge, one API call per summary, and compare")
    args = parser.parse_args(argv)
    if not args.run_dir and not args.summaries:
        parser.error("give a run folder, --summaries, or both")

    try:
        cases = {case.id: case for case in load_cases(repo / "cases")}
        found, skipped = saved_summaries(args.run_dir, cases) if args.run_dir else ([], 0)
        if args.summaries:
            found += made_up_summaries(args.summaries, cases)
        dataset = Dataset((example for example, _ in found), name="judge-check")
        outputs = {example.id: output for example, output in found}
        judge = restart_judge(client)
        # Every one before the first paid call, so a prompt that cannot be built costs nothing.
        prompts = {example.id: _prompt(judge, example, outputs[example.id]) for example in dataset}
    except (ValueError, OSError) as exc:
        print(f"judge_check: error: {exc}", file=sys.stderr)
        return 2
    calls = len(dataset) * judge.samples
    counts = f"summaries: {len(dataset)}"
    if skipped:
        counts += f"\nskipped, trials that ended as an error: {skipped}"

    if not args.paid:
        for example in dataset:
            prompt = prompts[example.id]
            print(f"===== {example.id}: {len(SYSTEM_PROMPT) + len(prompt)} characters =====\n"
                  f"--- system prompt ---\n{SYSTEM_PROMPT}\n--- prompt ---\n{prompt}\n")
        print(f"{counts}\njudge calls a paid check (--paid) would make: {calls}")
        return 0

    problems = setup_problems() if client is None else []
    if problems:
        print(f"judge_check: error: the judge cannot run: {'; '.join(problems)}", file=sys.stderr)
        return 2
    print(f"{counts}\njudge calls: {calls}", flush=True)
    result = Runner(lambda example: outputs[example.id], judge, pass_example=True, name="judge-check").run(dataset)
    result.config["judge"] = judge_settings(judge)
    # Before the save, which can fail: the calls are paid for.
    print(report(result), flush=True)
    try:
        print(f"\nsaved: {result.save(repo / 'runs' / 'judge-check')}")
    except OSError as exc:
        print(f"judge_check: error: the scores above could not be saved: {exc}", file=sys.stderr)
        return 1
    return 1 if result.errored_cases else 0


if __name__ == "__main__":
    sys.exit(main())
