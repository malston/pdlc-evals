"""Write grading.jsonl for a saved run, to grade the coordinator's summaries by hand.

    uv run python -m pdlc_evals.grading runs/coordinator-restart/<run id>

The file goes in the run folder, beside results.jsonl, one line per trial of
each case: id, trial (evalkit's number for it), transcript (its path), input
(the case description), output (the final text), reference (expected.md), and
one field per judge dimension. Each of those is null until you set it
to "pass" or "fail"; this command never fills one, and never replaces a
grading.jsonl that is already there. The judge's own scores and reasons are
left out, so you grade without seeing them.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from evalkit import ExampleResult, RunResult

from .judge import DIMENSIONS


def grading_row(result: ExampleResult) -> dict:
    return {
        "id": result.example.id,
        "trial": result.trial,
        # Both None for a trial recorded as an error, such as a failed pre-flight.
        "transcript": result.output["transcript"] if result.output else None,
        "input": result.example.input,
        "output": result.output["result_text"] if result.output else None,
        "reference": result.example.expected,
        **{dimension.name: None for dimension in DIMENSIONS},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="grading", description="Write grading.jsonl for a saved evalkit run.")
    parser.add_argument("run_dir", type=Path, help="a saved run folder, such as runs/coordinator-restart/<run id>")
    folder = parser.parse_args(argv).run_dir
    path = folder / "grading.jsonl"
    try:
        rows = [grading_row(result) for result in RunResult.load(folder)]
        with open(path, "x", encoding="utf-8") as handle:
            handle.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    except FileExistsError:
        print(f"grading: error: {path} already exists and may hold labels; move it first", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"grading: error: {exc}", file=sys.stderr)
        return 2
    print(f"{path}: {len(rows)} summaries to grade")
    return 0


if __name__ == "__main__":
    sys.exit(main())
