"""The evidence the judge gets beside a summary: what the coordinator saw before it wrote it.

A saved trial and a made-up summary meet in one shape, the "evidence" of
cases/judge/summaries.json, and go through evidence_block() from there:

    {"run_date": "YYYY-MM-DD HH:MM", in local time, as the case's notes are,
     "opening_message": the text the run was started with,
     "role": {"file": "agents/coordinator.md", "commit": a commit id of the plugin},
     "steps": [{"tool": its name, "input": {...}, "result": text, "failed": bool, "denied": bool}]}

trial_evidence() reads that shape from a trial's transcript. It takes the
coordinator's own tool calls and their results, and nothing else: no thinking,
no system, hook or init event, and no call of a subagent, whose result is all
that the coordinator saw.

The result of a call that reached outside the case folder could hold the
owner's personal files, so such a call is listed without it. What is checked is
the path a file tool was given and the text of a Bash command. That is no
guarantee: a script or a file pattern can reach there unseen.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import subprocess
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from .launcher import OPENING_MESSAGE
from .transcript import events, read_steps, simple_commands

# In characters, the tags included. A block over it is an error, never cut.
LIMIT = 60_000
ROLE_FILE = "agents/coordinator.md"
DATE_FORMAT = "%Y-%m-%d %H:%M"
FORM = {"run_date": str, "opening_message": str, "role": dict, "steps": list}
STEP_FORM = {"tool": str, "input": dict, "result": str, "failed": bool, "denied": bool}

# The tools whose input becomes the text of a file.
WRITERS = ("Edit", "MultiEdit", "NotebookEdit", "Write")
LEFT_OUT = "(left out: this call reached outside the case folder)"
NO_RESULT = "(none: the run ended before this call did)"
# The home folder or the account in the text of a command, other than by its path. HEAD~1 is neither.
HOME_PLACE = re.compile(r"(?<![\w.^@}~])~(?=[/\w])|\$\{?(?:HOME|USER|LOGNAME|CLAUDE_CONFIG_DIR)\b|\bexpanduser\b|\bPath\.home\b"
                        # env alone, which prints every variable; simple_commands() drops it as a wrapper.
                        r"|(?:^|[;&|(\n])\s*env\s*(?=$|[;&|)\n]|\d*>)")


def scrubber(case_root: str) -> Callable[[Any], Any]:
    """A function that writes the case folder as <case>, the home folder as ~ and the account's name as <account>,
    in a text or in every text of a JSON value."""
    swaps = []
    for place, name in ((case_root, "<case>"), (os.path.expanduser("~"), "~")):
        # A command may print the path with its links resolved, such as /private/var for /var on macOS.
        swaps += [(re.compile(re.escape(path) + r"(?![\w-])"), name)
                  for path in (os.path.realpath(place), place) if path != "/"]
    account = re.escape(pwd.getpwuid(os.getuid()).pw_name)
    swaps.append((re.compile(rf"(?<![^\W_]){account}(?![^\W_])"), "<account>"))

    def scrub(value: Any) -> Any:
        if isinstance(value, str):
            for pattern, name in swaps:
                value = pattern.sub(name, value)
        elif isinstance(value, Mapping):
            return {key: scrub(item) for key, item in value.items()}
        elif isinstance(value, list):
            return [scrub(item) for item in value]
        return value

    return scrub


def _names_home(command: str, scrub: Callable[[Any], Any], case_root: str) -> bool:
    """Whether a Bash command names a place in the home folder outside the case folder, climbs out of the case folder,
    or prints the shell's variables or aliases."""
    # scrub() writes a ~ for each home path left once the case folder's are gone, whatever stands before it.
    if HOME_PLACE.search(command) or scrub(command).count("~") > command.count("~"):
        return True
    home = os.path.expanduser("~") + "/"
    for simple in simple_commands(command, os.path.join(case_root, "product")):
        if simple.name in ("printenv", "alias") or simple.words[:2] == ("export", "-p"):
            return True
        for word in simple.words[1:] or ("~" if simple.name == "cd" else "",):
            path = os.path.normpath(os.path.join(simple.cwd, word)).rstrip("/") + "/"
            if word == "~" or not path.startswith(case_root + "/") and (".." in word.split("/") or home.startswith(path)):
                return True
    return False


def trial_evidence(output: Mapping[str, Any]) -> dict:
    """The evidence of a trial, from its transcript and what run_coordinator() returned."""
    transcript = Path(output["transcript"])
    scrub = scrubber(output["case_root"])
    seen = list(events(transcript))
    # The time of the coordinator's first message, in UTC. The init event has none.
    started = next((event["timestamp"] for event in seen if event.get("type") == "assistant" and event.get("timestamp")), None)
    if started is None:
        raise ValueError(f"{transcript} has no message with a timestamp, so the run's date is unknown")
    outside = {flag["tool_use_id"] for flag in output["outside_case_root"]}
    # The result event lists the denials; a run that was cut short has no such list.
    denied = {denial.get("tool_use_id") for denial in output["permission_denials"]}
    denied |= {event.get("tool_use_id") for event in seen if event.get("subtype") == "permission_denied"}
    calls = [step for step in read_steps(transcript) if step.tool]
    # Backwards, so that a subagent's call that reached outside also marks the call that started the subagent.
    for step in reversed(calls):
        if step.id in outside or step.tool == "Bash" and _names_home(str(step.input.get("command")), scrub, output["case_root"]):
            outside |= {step.id, step.parent}
    steps = []
    for step in calls:
        if step.subagent:
            continue
        result = LEFT_OUT if step.id in outside else NO_RESULT if step.result is None else step.result
        steps.append({"tool": step.tool, "input": scrub(step.input), "result": scrub(result),
                      "failed": step.failed, "denied": step.id in denied})
    return {
        # fromisoformat() reads no "Z" on Python 3.10.
        "run_date": datetime.fromisoformat(started.replace("Z", "+00:00")).astimezone().strftime(DATE_FORMAT),
        "opening_message": OPENING_MESSAGE,
        "role": {"file": ROLE_FILE, "commit": output["plugin_commit"]},
        "steps": steps,
    }


def _check(value: Any, form: Mapping[str, type], where: str) -> None:
    for key, kind in form.items():
        if not isinstance(value, Mapping) or not isinstance(value.get(key), kind):
            raise ValueError(f"evidence: {where}{key} is missing or of the wrong type")


def role_text(plugin_dir: str | Path | None, commit: str) -> str:
    """The coordinator's role at that commit of the plugin checkout, from git, so no run can have changed it."""
    if not plugin_dir:
        raise ValueError(f"set PDLC_PLUGIN_DIR to the plugin checkout; the judge reads {ROLE_FILE} from it")
    done = subprocess.run(["git", "-C", str(plugin_dir), "cat-file", "blob", f"{commit}:{ROLE_FILE}"],
                          capture_output=True, encoding="utf-8")
    if done.returncode != 0:
        raise ValueError(f"cannot read {ROLE_FILE} at commit {commit} in {plugin_dir}: {' '.join(done.stderr.split())}")
    return done.stdout.strip()


def evidence_block(evidence: Mapping[str, Any], plugin_dir: str | Path | None) -> str:
    """The evidence as the judge reads it. ValueError when its form is wrong or it is over LIMIT."""
    _check(evidence, FORM, "")
    _check(evidence["role"], {"file": str, "commit": str}, "role: ")
    if evidence["role"]["file"] != ROLE_FILE or not re.fullmatch(r"[0-9a-f]{7,40}", evidence["role"]["commit"]):
        raise ValueError(f"evidence: role needs the file {ROLE_FILE} and a commit id")
    try:
        datetime.strptime(evidence["run_date"], DATE_FORMAT)
    except ValueError:
        raise ValueError("evidence: run_date is not of the form YYYY-MM-DD HH:MM") from None
    calls = []
    for number, step in enumerate(evidence["steps"], 1):
        _check(step, STEP_FORM, f"step {number}: ")
        marks = ", ".join(mark for mark, holds in (
            ("denied", step["denied"]), ("failed", step["failed"]),
            ("the coordinator's own writing", step["tool"] in WRITERS)) if holds)
        calls.append(f"[{number}] {step['tool']}" + (f" ({marks})" if marks else "")
                     + f"\ninput: {json.dumps(step['input'], ensure_ascii=False)}\nresult:\n{step['result']}")
    block = "\n\n".join([
        f"<evidence>\n<run_date>{evidence['run_date']}</run_date>",
        f"<opening_message>{evidence['opening_message']}</opening_message>",
        "<tool_calls>\n" + "\n\n".join(calls) + "\n</tool_calls>",
        f"<coordinator_role>\n{role_text(plugin_dir, evidence['role']['commit'])}\n</coordinator_role>\n</evidence>",
    ])
    if len(block) > LIMIT:
        raise ValueError(f"the evidence is {len(block)} characters, over the limit of {LIMIT}")
    return block
