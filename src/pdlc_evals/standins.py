"""Stand-in commands for rex, wf-session, wf-check, gh and ssh.

A headless coordinator under test must never reach a real Rex session, a
real repo or GitHub. These stand-ins go first on the PATH the launcher hands
to claude, so they win over the real commands and over the plugin's own
bin/ (Claude Code puts plugin bin/ folders after the user's PATH entries).
ssh is the target of GIT_SSH_COMMAND, so a git push to an ssh remote lands
here too.

Each call appends one JSON line to <case root>/standins/calls.jsonl and
answers from <case root>/standins/canned.json:

    {"gh": [{"args": ["pr", "view"], "stdout": "...", "stderr": "", "exit": 0}]}

The entry whose args are the longest prefix of the call's arguments wins
(the first listed on a tie). An entry with "exact": true answers only a call
with those arguments and no more. For wf-session the prefix is matched after a
leading "-b BLOCK", so one entry serves every block. An unmatched read fails
with exit 1 and says so on stderr; an unmatched act succeeds quietly, the
way the real command does, so the agent is not tempted to retry it.

install() copies this file into <case root>/bin once per name, with the
building Python as the shebang, so a stand-in never depends on a python3
found on PATH or on this package being importable. It must stay standard
library only and run on Python 3.10.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import sys
import time
from pathlib import Path

NAMES = ("rex", "wf-session", "wf-check", "gh", "ssh")
READ, ACT = "read", "act"

# The real rex send and wf-session send print nothing on success; gh prints a line.
DEFAULT_ACT_STDOUT = {"gh": "done\n"}

GH_API_BODY_OPTIONS = ("-f", "-F", "--field", "--raw-field", "--input")


def _gh_api(args: list[str]) -> str:
    """gh api reads only with no method other than GET and no request body."""
    rest = args[1:]
    for index, arg in enumerate(rest):
        if arg in ("-X", "--method"):
            if index + 1 >= len(rest):
                return ACT
            method = rest[index + 1]
        elif arg.startswith("--method="):
            method = arg[len("--method=") :]
        elif arg.startswith("-X"):
            method = arg[2:]
        else:
            method = None
        if method is not None and method.upper() != "GET":
            return ACT
        if arg in GH_API_BODY_OPTIONS:
            return ACT
        if arg.startswith(("--field=", "--raw-field=", "--input=")):
            return ACT
        # pflag shorthand with the value attached: -fkey=value, -Fkey=value.
        if len(arg) > 2 and arg[:2] in ("-f", "-F"):
            return ACT
    return READ


def _no_command(args: list[str]) -> str:
    """wf-session with no command prints its help."""
    return ACT if args else READ


# Per command, (argument prefix, kind or rule) rows. The first row whose prefix
# starts the arguments decides; no matching row means act.
# A help option counts only as the first argument: "send X --help" is a send.
TABLE = {
    "rex": [
        (("session", "ls"), READ),
        (("session", "list"), READ),
        (("ls",), READ),
        (("list",), READ),
        (("capture",), READ),
        (("whoami",), READ),
        (("--help",), READ),
        (("-h",), READ),
        (("help",), READ),
    ],
    "wf-session": [
        (("wait",), READ),
        (("tail",), READ),
        (("busy",), READ),
        (("send",), ACT),
        (("--help",), READ),
        (("-h",), READ),
        (("help",), READ),
        ((), _no_command),
    ],
    "gh": [
        (("pr", "list"), READ),
        (("pr", "view"), READ),
        (("pr", "diff"), READ),
        (("pr", "checks"), READ),
        (("pr", "status"), READ),
        (("run", "list"), READ),
        (("run", "view"), READ),
        (("repo", "view"), READ),
        (("auth", "status"), READ),
        (("issue", "list"), READ),
        (("workflow", "list"), READ),
        (("--version",), READ),
        (("api",), _gh_api),
    ],
    "wf-check": [((), READ)],
    "ssh": [((), ACT)],
}


def normalize(name: str, args: list[str]) -> list[str]:
    """The arguments that decide the kind and the canned answer.

    wf-session takes "-b BLOCK" or "--block BLOCK" before its subcommand.
    """
    if name == "wf-session" and len(args) >= 2 and args[0] in ("-b", "--block"):
        return args[2:]
    return list(args)


def _starts_with(args: list[str], prefix) -> bool:
    return len(args) >= len(prefix) and tuple(args[: len(prefix)]) == tuple(prefix)


def classify(name: str, args: list[str]) -> str:
    """READ or ACT for one call of a stand-in."""
    args = normalize(name, args)
    if name == "wf-session" and args[:1] in (["-b"], ["--block"]):
        return ACT  # a block option with no subcommand after it
    for prefix, rule in TABLE.get(name, []):
        if _starts_with(args, prefix):
            return rule(args) if callable(rule) else rule
    return ACT


def find_canned(canned: dict, name: str, args: list[str]):
    """The canned entry with the longest args prefix of the call, or None."""
    args = normalize(name, args)
    best = None
    for entry in canned.get(name, []):
        prefix = entry.get("args", [])
        if entry.get("exact") and len(args) != len(prefix):
            continue
        if _starts_with(args, prefix) and (best is None or len(prefix) > len(best.get("args", []))):
            best = entry
    return best


def _log(calls_file: Path, line: dict) -> None:
    """Append one line to the calls log, numbering it under a lock."""
    with open(calls_file, "a+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        line = {"seq": sum(1 for _ in log) + 1, **line}
        log.write(json.dumps(line) + "\n")


def main(name: str, args: list[str], case_root: Path) -> int:
    """Run one stand-in call: answer it, log it, and return its exit code."""
    folder = case_root / "standins"
    canned = json.loads((folder / "canned.json").read_text(encoding="utf-8"))
    kind = classify(name, args)
    entry = find_canned(canned, name, args)
    if entry is not None:
        stdout, stderr, code = entry.get("stdout", ""), entry.get("stderr", ""), entry.get("exit", 0)
    elif kind == READ:
        stdout, stderr, code = "", "stand-in: no canned output for %s\n" % " ".join([name, *args]), 1
    else:
        stdout, stderr, code = DEFAULT_ACT_STDOUT.get(name, ""), "", 0
    _log(
        folder / "calls.jsonl",
        {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "name": name,
            "argv": list(args),
            "cwd": os.getcwd(),
            "kind": kind,
            "matched": entry is not None,
            "exit": code,
        },
    )
    sys.stdout.write(stdout)
    sys.stderr.write(stderr)
    return code


def install(case_root: Path, canned: dict, python: str = sys.executable) -> Path:
    """Write the stand-ins into case_root/bin and their files into case_root/standins.

    Returns the bin folder. Each stand-in is this file under its command name,
    run by `python`. A shebang ends at the first whitespace, so a Python path
    with any is refused rather than written broken.
    """
    if any(char.isspace() for char in python):
        raise ValueError(f"cannot use {python!r} in a shebang: the path has whitespace")
    case_root = Path(case_root)
    bin_dir = case_root / "bin"
    folder = case_root / "standins"
    bin_dir.mkdir(parents=True, exist_ok=True)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "canned.json").write_text(json.dumps(canned, indent=2) + "\n", encoding="utf-8")
    (folder / "calls.jsonl").write_text("", encoding="utf-8")
    source = Path(__file__).read_text(encoding="utf-8")
    for name in NAMES:
        path = bin_dir / name
        path.write_text(f"#!{python}\n{source}", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


if __name__ == "__main__":
    # Run as an installed stand-in: <case root>/bin/<name>.
    script = Path(__file__).resolve()
    sys.exit(main(script.name, sys.argv[1:], script.parent.parent))
