"""The run facts: short texts on what shaped a run, which evalkit saves and compares.

evalkit compares two runs only when the facts in MUST_MATCH are equal, and
shows a change of any other. It prints every fact in full, so no fact
holds a path or a name. A path may go into a hash.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any, Sequence

import evalkit

from . import judge
from .cases import RestartCase
from .launcher import LaunchConfig, Setup

MUST_MATCH = ("coordinator model", "judge", "eval code", "evalkit code", "cases", "command", "kit", "instruction files")
EVAL_CODE = Path(__file__).parent
EVALKIT_CODE = Path(evalkit.__file__).parent
# Commands of their own, which the eval does not import.
NOT_IN_A_RUN = ("judge_check.py", "grading.py")


def _digest(value: Any) -> str:
    """One hash of a JSON value; the order of an object's keys does not matter."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _code(folder: Path, leave_out: tuple[str, ...] = ()) -> str:
    """One hash of the names and contents of the *.py files under folder, without those in leave_out."""
    names = {path.relative_to(folder).as_posix(): path for path in folder.rglob("*.py")}
    return _digest({name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in names.items() if name not in leave_out})


def run_facts(config: LaunchConfig, setup: Setup, cases: Sequence[RestartCase]) -> dict[str, str]:
    """Every fact of a run. config is the run's own, setup what check_setup() found with it, and cases all it loaded."""
    return {
        "coordinator model": config.model,
        "judge": f"{judge.JUDGE_MODEL}, effort {judge.JUDGE_EFFORT}, samples {judge.JUDGE_SAMPLES}",
        "eval code": _code(EVAL_CODE, NOT_IN_A_RUN),
        "evalkit code": _code(EVALKIT_CODE),
        # As loaded, so a stray file in cases/ does not count, nor an edit after the start.
        "cases": _digest([dataclasses.asdict(case) for case in cases]),
        "command": _digest(config.command),
        "kit": _digest([[kit.name, *kit.args] for kit in setup.kits]) if setup.kits else "none",
        "instruction files": _digest(setup.instructions),
        "plugin commit": setup.plugin_commit,
        "settings files": _digest(setup.settings),
        "Claude Code": setup.claude_version,
        "budget per trial": f"${config.budget_usd:.2f}",
    }
