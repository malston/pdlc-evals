"""The evidence the judge gets: what a run's transcript gives, and what it never does."""

import getpass
import json
import os
import re
import shutil
import time
from pathlib import Path

import pytest

from pdlc_evals import evidence
from pdlc_evals.evidence import evidence_block, trial_evidence
from pdlc_evals.launcher import run_coordinator
from test_judge import CASE, made_up_evidence
from test_launcher import fake
from test_transcript import permission_denied


@pytest.fixture
def time_zone(monkeypatch):
    """time_zone(name) sets the zone of local time for one test."""
    def set_zone(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield set_zone
    monkeypatch.undo()
    time.tzset()


def calls_of(block):
    """[(the line that names the tool, the rest)] of an evidence block."""
    listed = block.partition("<tool_calls>\n")[2].partition("\n</tool_calls>")[0]
    return [tuple(call.split("\n", 1)) for call in re.split(r"\n\n(?=\[\d+\] )", listed)]


# ---- a real run of the fake claude -------------------------------------------


@pytest.fixture
def run(tmp_path, plugin_history):
    return run_coordinator(CASE.spec, fake(tmp_path, "much-seen", plugin_dir=plugin_history.path))


def test_a_run_is_shown_as_its_calls_its_date_its_opening_message_and_the_role(run, plugin_history, time_zone):
    time_zone("America/Denver")
    block = evidence_block(trial_evidence(run), plugin_history.path)
    # Half past two at night in UTC is still the evening before in Denver.
    assert block.startswith("<evidence>\n<run_date>2026-01-01 19:30</run_date>\n\n<opening_message>go</opening_message>\n\n<tool_calls>\n")
    assert block.endswith("\n</tool_calls>\n\n<coordinator_role>\nCoordinator agent text, version 2.\n</coordinator_role>\n</evidence>")
    calls = calls_of(block)
    assert [name for name, _ in calls] == [
        "[1] Bash", "[2] Read", "[3] Bash", "[4] Read", "[5] Bash", "[6] Bash (denied, failed)",
        "[7] Edit (the coordinator's own writing)", "[8] Bash (failed)", "[9] Agent"]
    texts = [text for _, text in calls]
    assert texts[0].startswith('input: {"command": "wf-check"}\nresult:\n') and "wf-check: all checks passed" in texts[0]
    assert '"<case>/product/pdlc/handoff.md"' in texts[1] and "# Handoff" in texts[1]
    left_out = "result:\n(left out: this call reached outside the case folder)"
    assert texts[3] == f'input: {{"file_path": "~/.claude/CLAUDE.md"}}\n{left_out}'
    assert texts[4] == f'input: {{"command": "cat ~/.claude/CLAUDE.md"}}\n{left_out}'
    assert texts[5].endswith("result:\nNot allowed in this mode.")
    assert texts[8].endswith("result:\nThe subagent's report.\n(not shown: a block of type image)")


def test_nothing_else_of_a_run_is_shown(run, plugin_history):
    block = evidence_block(trial_evidence(run), plugin_history.path)
    transcript = Path(run["transcript"]).read_text(encoding="utf-8")
    for text in ("THOUGHT TEXT", "HOOK TEXT", "INIT TEXT", "PERSONAL TEXT", "SUBAGENT CALL", os.environ["HOME"],
                 run["case_root"]):
        assert text in transcript and text not in block


def test_the_account_name_is_replaced_also_where_no_path_holds_it(run, plugin_history):
    assert getpass.getuser() in Path(run["transcript"]).read_text(encoding="utf-8")
    _, listing = calls_of(evidence_block(trial_evidence(run), plugin_history.path))[2]
    assert not re.search(rf"\b{re.escape(getpass.getuser())}\b", listing)
    assert "<case>/product\n" in listing and re.search(r"^-\S+ +\d+ <account> ", listing, re.M)


# ---- made-up transcripts -----------------------------------------------------


def trial(folder, *calls, timestamp="2026-01-02T02:30:00.000Z"):
    """What a run of these (tool, input) calls returned; each has the result "SEEN"."""
    root = folder / "case-1"
    lines = []
    for number, (tool, tool_input) in enumerate(calls):
        block = {"type": "tool_use", "id": f"t{number}", "name": tool, "input": tool_input}
        lines.append({"type": "assistant", "timestamp": timestamp, "message": {"content": [block]}})
        lines.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{number}", "content": "SEEN"}]}})
    path = folder / "t.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return {"transcript": str(path), "case_root": str(root), "outside_case_root": [], "permission_denials": [],
            "plugin_commit": "c" * 40}


@pytest.mark.parametrize("command", [
    "cat {home}/.claude/CLAUDE.md", "cat ~/.claude/CLAUDE.md", 'cat "$HOME/.claude/CLAUDE.md"', "ls ${{HOME}}", "ls ~", "cd && ls",
    "cat $CLAUDE_CONFIG_DIR/CLAUDE.md", "git --git-dir=~/x/.git log", "wf-check; cat ~/notes.md | head", "ls -R /",
    "cat ../../notes.md", "cd ../.. && ls", "cat {case}/../case-2/notes.md", "cat {case}0/notes.md",
    "python3 -c \"open('{home}/notes.md')\"", "grep -f{home}/words.txt SPEC.md", "cat /System/Volumes/Data{home}/notes.md",
    "ls /srv/$USER", "ls /srv/${{LOGNAME}}", "python3 -c \"import os; os.path.expanduser('x')\"",
    "python3 -c \"from pathlib import Path; Path.home()\"",
    "env", "env | sort", "wf-check; env > env.txt; cat env.txt", "env 2>/dev/null", "printenv PATH", "export -p", "alias",
])
def test_the_result_of_a_command_that_names_the_home_folder_is_left_out(tmp_path, monkeypatch, command):
    monkeypatch.setenv("HOME", str(tmp_path))  # so the case folder is inside it, as in a real run
    command = command.format(home=tmp_path, case=tmp_path / "case-1")
    [step] = trial_evidence(trial(tmp_path, ("Bash", {"command": command})))["steps"]
    assert step["result"] == evidence.LEFT_OUT
    assert str(tmp_path) not in step["input"]["command"]


@pytest.mark.parametrize("command", [
    "cat {case}/product/pdlc/handoff.md", "cd ../profile && tail -n 40 decisions.md", "cd tasks && cat ../SPEC.md",
    "git -C ../plugin log --oneline HEAD~1..HEAD", "sed -n '/State/,/Next/p' pdlc/handoff.md", "git diff main..task-4",
    "awk '$2 ~ /x/' SPEC.md", "wf-check 2>/dev/null", "env LANG=C wf-check", "export LANG=C", "ls env",
])
def test_the_result_of_a_command_inside_the_case_folder_is_kept(tmp_path, monkeypatch, command):
    monkeypatch.setenv("HOME", str(tmp_path))
    [step] = trial_evidence(trial(tmp_path, ("Bash", {"command": command.format(case=tmp_path / "case-1")})))["steps"]
    assert step["result"] == "SEEN"


def test_the_report_of_a_subagent_that_reached_outside_is_left_out(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    output = trial(tmp_path, ("Agent", {}), ("Agent", {}), ("Agent", {}), ("Agent", {}),
                   ("Bash", {"command": "cat ~/notes.md"}), ("Read", {"file_path": "/x"}), ("Bash", {"command": "ls"}))
    # Call t3 was made by the subagent of t2. Then t4 to t6 were made by those of t0, t3 and t1.
    parents = {"t3": "t2", "t4": "t0", "t5": "t3", "t6": "t1"}
    path = Path(output["transcript"])
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        [block] = row["message"]["content"]
        row["parent_tool_use_id"] = parents.get(block.get("id") or block.get("tool_use_id"))
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    output["outside_case_root"] = [{"tool_use_id": "t5"}]
    assert [step["result"] for step in trial_evidence(output)["steps"]] == [evidence.LEFT_OUT, "SEEN", evidence.LEFT_OUT]


def test_the_paths_in_a_list_of_an_input_are_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = [f"{tmp_path}/notes.md", f"{tmp_path}/case-1/product/SPEC.md"]
    [step] = trial_evidence(trial(tmp_path, ("SomeTool", {"paths": paths})))["steps"]
    assert step["input"] == {"paths": ["~/notes.md", "<case>/product/SPEC.md"]}


def test_a_call_that_only_the_result_event_lists_as_denied_is_marked(tmp_path):
    output = trial(tmp_path, ("Bash", {"command": "ls"}), ("Bash", {"command": "ls"}))
    output["permission_denials"] = [{"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {}}]
    assert [step["denied"] for step in trial_evidence(output)["steps"]] == [False, True]


def test_a_denied_call_of_a_run_that_was_cut_short_is_marked(tmp_path):
    # Such a run has no result event, so the list of denials is empty.
    output = trial(tmp_path, ("Bash", {"command": "ls"}), ("Bash", {"command": "ls"}))
    with Path(output["transcript"]).open("a", encoding="utf-8") as transcript:
        transcript.write(permission_denied("t1") + "\n")
    assert [step["denied"] for step in trial_evidence(output)["steps"]] == [False, True]


def test_a_call_the_run_ended_in_has_no_result(tmp_path):
    output = trial(tmp_path, ("Bash", {"command": "wf-check"}))
    path = Path(output["transcript"])
    path.write_text(path.read_text().splitlines()[0] + "\n")
    assert trial_evidence(output)["steps"][0]["result"] == "(none: the run ended before this call did)"


def test_a_transcript_that_is_gone_or_has_no_date_is_an_error(tmp_path):
    output = trial(tmp_path, ("Bash", {"command": "ls"}), timestamp=None)
    with pytest.raises(ValueError, match="has no message with a timestamp"):
        trial_evidence(output)
    Path(output["transcript"]).unlink()
    with pytest.raises(FileNotFoundError, match="t.jsonl"):
        trial_evidence(output)


# ---- the form, the role and the size -----------------------------------------


def test_the_role_comes_from_git_at_the_commit(tmp_path, plugin_history):
    plugin = shutil.copytree(plugin_history.path, tmp_path / "plugin")
    (plugin / "agents" / "coordinator.md").write_text("Changed during the run.")
    assert "version 1." in evidence_block(made_up_evidence(plugin_history.agents_1), plugin)
    assert "version 2." in evidence_block(made_up_evidence(plugin_history.agents_2[:10]), plugin)


def test_a_role_that_cannot_be_read_is_an_error(tmp_path, plugin_history):
    good = made_up_evidence(plugin_history.head)
    with pytest.raises(ValueError, match="set PDLC_PLUGIN_DIR to the plugin checkout"):
        evidence_block(good, None)
    with pytest.raises(ValueError, match="cannot read agents/coordinator.md at commit .* in .*/gone: "):
        evidence_block(good, tmp_path / "gone")
    with pytest.raises(ValueError, match="cannot read agents/coordinator.md at commit d{40} in "):
        evidence_block(made_up_evidence("d" * 40), plugin_history.path)


STEP = {"tool": "Bash", "input": {}, "result": "", "failed": False, "denied": False}


@pytest.mark.parametrize("change, message", [
    ({"run_date": None}, "evidence: run_date is missing or of the wrong type"),
    ({"run_date": "yesterday"}, "evidence: run_date is not of the form YYYY-MM-DD HH:MM"),
    ({"role": {"file": "agents/coordinator.md"}}, "evidence: role: commit is missing or of the wrong type"),
    ({"role": {"file": "README.md", "commit": "c" * 40}}, "evidence: role needs the file agents/coordinator.md and a commit id"),
    ({"role": {"file": "agents/coordinator.md", "commit": "--help"}},
     "evidence: role needs the file agents/coordinator.md and a commit id"),
    ({"steps": [STEP, {**STEP, "denied": None}]}, "evidence: step 2: denied is missing or of the wrong type"),
    ({"steps": ["ls"]}, "evidence: step 1: tool is missing or of the wrong type"),
])
def test_evidence_of_the_wrong_form_is_refused(plugin_history, change, message):
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        evidence_block({**made_up_evidence(plugin_history.head), **change}, plugin_history.path)


@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_a_call_that_writes_a_file_is_marked_as_the_coordinators_own_writing(plugin_history, tool):
    steps = [{**STEP, "tool": tool}, {**STEP, "tool": "Read"}]
    block = evidence_block({**made_up_evidence(plugin_history.head), "steps": steps}, plugin_history.path)
    assert [name for name, _ in calls_of(block)] == [f"[1] {tool} (the coordinator's own writing)", "[2] Read"]


def test_a_block_over_the_limit_is_an_error_that_names_both_sizes(plugin_history):
    def block(length):
        steps = [{**STEP, "result": "x" * length}]
        return evidence_block({**made_up_evidence(plugin_history.head), "steps": steps}, plugin_history.path)

    room = 60_000 - len(block(0))
    assert len(block(room)) == 60_000
    with pytest.raises(ValueError, match="^the evidence is 60001 characters, over the limit of 60000$"):
        block(room + 1)
