"""Read deny rules for the folders that hold the answers, in every checkout of this repo.

Sandboxed Bash can read most of the user's files, so without these rules a
trial could open expected.md, the scorers or an earlier run. git needs a rule
too, since `git show` prints any committed file. .venv gets none: the
stand-ins run its Python, and it holds no answers.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Sequence

from .caseroot import git_env
from .protected import Protection, read_rule

REPO = Path(__file__).resolve().parents[2]
ANSWER_FOLDERS = ("cases", "evals", "runs", "src", "tests", "work", ".git")


def _checkouts(clone: Path, guard: Protection) -> list[Path]:
    """clone and every other worktree of its repo, or clone alone when it is a copy without git."""
    if not clone.is_dir():
        raise ValueError(f"{clone} is not a folder, so its answers cannot be hidden")
    if not (clone / ".git").exists():
        return [clone]
    done = subprocess.run(["git", "-C", str(clone), "worktree", "list", "--porcelain"], capture_output=True, text=True,
                          env=git_env(Path(os.devnull), guard))
    if done.returncode != 0:
        raise ValueError(f"cannot list the worktrees of {clone}: {done.stderr.strip()}")
    return [Path(line.removeprefix("worktree ")) for line in done.stdout.splitlines() if line.startswith("worktree ")]


def answer_folders(clones: Sequence[Path], guard: Protection) -> list[Path]:
    """Every answer folder of each clone and its worktrees, whether or not it exists yet. ValueError for a bad clone."""
    checkouts = dict.fromkeys(tree.resolve() for clone in clones for tree in _checkouts(Path(clone), guard))
    return [checkout / name for checkout in checkouts for name in ANSWER_FOLDERS]


def earlier_runs(work_dir: Path) -> list[Path]:
    """The work folders of other runs beside work_dir: each folder there that holds transcripts/."""
    return sorted(found.parent for found in work_dir.parent.glob("*/transcripts") if found.parent != work_dir)


def private_folders(folders: Sequence[Path]) -> list[Path]:
    """Each of the user's own extra folders, links resolved. ValueError for one that is no folder, so a typo hides nothing unseen."""
    for folder in folders:
        if not Path(folder).is_dir():
            raise ValueError(f"PDLC_EVALS_PRIVATE_FOLDERS: {folder} is not a folder")
    return [Path(folder).resolve() for folder in folders]


def deny_rules(folders: Sequence[Path]) -> list[str]:
    return [read_rule(str(folder), "an answer folder") for folder in folders]
