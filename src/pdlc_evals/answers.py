"""Read deny rules for the folders that hold the answers, in every checkout of this repo.

Sandboxed Bash can read most of the user's files, so without these rules a
trial could open expected.md, the scorers or an earlier run. git needs a rule
too, since `git show` prints any committed file. .venv gets none: the
stand-ins run its Python, and it holds no answers.

A folder the user's [[protected]] entries cover is never touched here. Its own
entry already denies it, so it is left out.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Sequence

from .caseroot import git_env
from .protected import Protection, read_rule
from .provenance import link_free, walk

REPO = Path(__file__).resolve().parents[2]
ANSWER_FOLDERS = ("cases", "evals", "runs", "src", "tests", "work", ".git")


def _checkouts(clone: Path, guard: Protection) -> list[Path]:
    """clone and every other worktree of its repo, link-free, or clone alone when it is a copy without git."""
    real, covered = walk(clone, guard)
    if covered:
        return []
    if real is None or not real.is_dir():
        raise ValueError(f"{clone} is not a folder, so its answers cannot be hidden")
    clone = real
    if not (clone / ".git").exists():
        return [clone]
    done = subprocess.run(["git", "-C", str(clone), "worktree", "list", "--porcelain"], capture_output=True, text=True,
                          env=git_env(Path(os.devnull), guard))
    if done.returncode != 0:
        raise ValueError(f"cannot list the worktrees of {clone}: {done.stderr.strip()}")
    trees = [Path(line.removeprefix("worktree ")) for line in done.stdout.splitlines() if line.startswith("worktree ")]
    # A worktree whose folder is gone keeps its rules, in case it comes back.
    return [real or tree for tree in trees for real, covered in [walk(tree, guard)] if not covered]


def answer_folders(clones: Sequence[Path], guard: Protection) -> list[Path]:
    """Every answer folder of each clone and its worktrees, whether or not it exists yet. ValueError for a bad clone."""
    checkouts = dict.fromkeys(tree for clone in clones for tree in _checkouts(Path(clone), guard))
    return [checkout / name for checkout in checkouts for name in ANSWER_FOLDERS]


def earlier_runs(work_dir: Path, guard: Protection) -> list[Path]:
    """The work folders of other runs beside work_dir, link-free: each folder there that holds transcripts/."""
    beside = link_free(work_dir.parent, guard)
    if beside is None:
        return []
    try:
        names = os.listdir(beside)
    except OSError as exc:
        raise ValueError(f"cannot look for earlier runs in {beside}: {exc.strerror}") from exc
    found = {link_free(beside / name, guard) for name in names} - {None, work_dir}
    return sorted(folder for folder in found if link_free(folder / "transcripts", guard))


def private_folders(folders: Sequence[Path], guard: Protection) -> list[Path]:
    """Each of the user's own extra folders, links resolved. ValueError for one that is no folder, so a typo hides nothing unseen."""
    found = []
    for folder in folders:
        real, covered = walk(Path(folder), guard)
        if covered:
            continue
        if real is None or not real.is_dir():
            raise ValueError(f"PDLC_EVALS_PRIVATE_FOLDERS: {folder} is not a folder")
        found.append(real)
    return found


def deny_rules(folders: Sequence[Path]) -> list[str]:
    return [read_rule(str(folder), "an answer folder") for folder in folders]
