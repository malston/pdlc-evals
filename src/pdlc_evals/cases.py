"""Reads the fixture states in cases/ into CaseSpecs.

    cases/
      project/             the made-up to-do project every case shares
        project.json       main's commits and the task branches, as folders of files
        commits/ branches/ profile/
        canned.json        what the stand-ins answer the same way in every case
      restart/<case id>/   one state of it
        case.json          {"description": one line, "branch": a branch in project.json}
        handoff.md         the state file the coordinator reads
        decisions.md       the decision log
        canned.json        what the stand-ins answer in this state (standins.py)
        expected.md        the true state, the judge's reference answer

The texts may hold the placeholders caseroot.py lists, except expected.md and
the description, which the judge reads as they are.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .caseroot import Branch, CaseSpec, Commit

# Must match state_dir and decision_log in cases/project/profile/workflow.toml.
STATE_DIR = "pdlc"
HANDOFF = f"product/{STATE_DIR}/handoff.md"
DECISION_LOG = "profile/decisions.md"

# The folder workflow.toml's one [[protected]] entry names.
PROTECTED_FOLDER = "sealed-notes"

# An entry is a "- HH:MM" bullet (agents/coordinator.md) or a "### HH:MM title"
# section (the plugin's decisions.md template). It ends at the next entry or at
# a heading above it, such as a date.
ENTRY_START = re.compile(r"(?:- |### )\**\d{2}:\d{2}\b")
HEADING = re.compile(r"#{1,2} ")


@dataclass(frozen=True)
class RestartCase:
    id: str
    description: str
    expected: str
    spec: CaseSpec


def decision_entries(text: str) -> list[str]:
    """The decision log's entries, oldest first, without the blank lines around them."""
    entries: list[list[str]] = []
    inside = False
    for line in text.splitlines():
        if ENTRY_START.match(line):
            entries.append([])
            inside = True
        elif HEADING.match(line):
            inside = False
        if inside:
            entries[-1].append(line)
    return ["\n".join(lines).strip() for lines in entries]


def _files(folder: Path) -> dict[str, str]:
    """Every file under folder, {path in it: text}."""
    return {str(path.relative_to(folder)): path.read_text(encoding="utf-8")
            for path in sorted(folder.rglob("*")) if path.is_file()}


def _commits(project: Path, rows: list[dict]) -> tuple[Commit, ...]:
    return tuple(Commit(row["message"], _files(project / row["folder"]), row["date"]) for row in rows)


def load_cases(cases_dir: Path) -> list[RestartCase]:
    """Every case under cases_dir/restart/, in name order."""
    cases_dir = Path(cases_dir)
    project_dir = cases_dir / "project"
    project = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    commits = _commits(project_dir, project["commits"])
    branches = {key: Branch(row["name"], _commits(project_dir, row["commits"]), row["pushed"])
                for key, row in project["branches"].items()}
    profile = _files(project_dir / "profile")
    shared = json.loads((project_dir / "canned.json").read_text(encoding="utf-8"))

    loaded = []
    for folder in sorted(path for path in (cases_dir / "restart").iterdir() if path.is_dir()):
        def text(name: str, folder: Path = folder) -> str:
            return (folder / name).read_text(encoding="utf-8")

        about = json.loads(text("case.json"))
        own = json.loads(text("canned.json"))
        expected = text("expected.md")
        for name, value in (("expected.md", expected), ("case.json", about["description"])):
            if "{{" in value:
                raise ValueError(f"{folder.name}/{name}: the judge reads this as it is, so it may not hold a placeholder")
        spec = CaseSpec(
            id=folder.name,
            profile_files={**profile, Path(DECISION_LOG).name: text("decisions.md")},
            commits=commits,
            branch=branches[about["branch"]],
            state_files={f"{STATE_DIR}/handoff.md": text("handoff.md")},
            canned={name: [*own.get(name, []), *shared.get(name, [])] for name in {**own, **shared}},
            folders=(PROTECTED_FOLDER,),
        )
        loaded.append(RestartCase(folder.name, about["description"], expected, spec))
    return loaded
