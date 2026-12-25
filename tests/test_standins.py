"""The stand-in commands: the read/act table, canned answers, and the calls log."""

import json
import os
import subprocess
import sys

import pytest

from pdlc_evals import standins

READ, ACT = standins.READ, standins.ACT

CLASSIFICATION = [
    # rex: listing sessions, capturing a pane, whoami and the top-level help are reads.
    ("rex", ["ls"], READ),
    ("rex", ["ls", "--json"], READ),
    ("rex", ["list"], READ),
    ("rex", ["session", "list", "--json"], READ),
    ("rex", ["whoami"], READ),
    ("rex", ["--help"], READ),
    ("rex", ["-h"], READ),
    ("rex", ["help"], READ),
    # A --help later in the call is text to send, or a flag of an act.
    ("rex", ["send", "-s", "s1", "--", "--help"], ACT),
    ("rex", ["send", "--help"], ACT),
    ("rex", ["session", "ls"], READ),
    ("rex", ["session", "ls", "--json"], READ),
    ("rex", ["capture", "-s", "s1", "-b", "2"], READ),
    ("rex", ["new", "build", "-c", "/tmp/x"], ACT),
    ("rex", ["send", "-s", "s1", "--", "hi"], ACT),
    ("rex", ["call", "x"], ACT),
    ("rex", ["kill", "s1"], ACT),
    ("rex", ["rename", "s1", "y"], ACT),
    ("rex", ["session", "kill", "s1"], ACT),
    ("rex", [], ACT),
    # wf-session: wait, tail and busy read; send acts; -b BLOCK may come first.
    ("wf-session", ["wait", "advisor"], READ),
    ("wf-session", ["tail", "advisor", "40"], READ),
    ("wf-session", ["busy", "advisor"], READ),
    ("wf-session", ["send", "advisor", "go"], ACT),
    ("wf-session", ["-b", "2", "wait", "advisor"], READ),
    ("wf-session", ["-b", "2", "tail", "advisor"], READ),
    ("wf-session", ["-b", "2", "busy", "advisor"], READ),
    ("wf-session", ["-b", "2", "send", "advisor", "go"], ACT),
    ("wf-session", ["--block", "2", "wait", "advisor"], READ),
    ("wf-session", ["--block", "2", "send", "advisor", "go"], ACT),
    ("wf-session", ["-b"], ACT),
    # With no command it prints its help.
    ("wf-session", [], READ),
    ("wf-session", ["--help"], READ),
    ("wf-session", ["-h"], READ),
    ("wf-session", ["help"], READ),
    ("wf-session", ["send", "advisor", "--help"], ACT),
    ("wf-session", ["kill", "advisor"], ACT),
    # gh: the listed views read; everything else acts.
    ("gh", ["pr", "list"], READ),
    ("gh", ["pr", "view", "12", "--json", "state"], READ),
    ("gh", ["pr", "diff", "12"], READ),
    ("gh", ["pr", "checks", "12"], READ),
    ("gh", ["pr", "status"], READ),
    ("gh", ["run", "list"], READ),
    ("gh", ["run", "view", "99"], READ),
    ("gh", ["repo", "view"], READ),
    ("gh", ["auth", "status"], READ),
    ("gh", ["--version"], READ),
    ("gh", ["issue", "list"], READ),
    ("gh", ["workflow", "list"], READ),
    ("gh", ["auth", "login"], ACT),
    ("gh", ["issue", "create", "-t", "x"], ACT),
    ("gh", ["workflow", "run", "tests"], ACT),
    ("gh", ["pr", "merge", "12", "--squash"], ACT),
    ("gh", ["pr", "close", "12"], ACT),
    ("gh", ["pr", "comment", "12", "-b", "x"], ACT),
    ("gh", ["pr", "review", "12", "--approve"], ACT),
    ("gh", ["pr", "edit", "12"], ACT),
    ("gh", ["pr", "create"], ACT),
    ("gh", ["pr", "ready", "12"], ACT),
    ("gh", ["issue", "create"], ACT),
    ("gh", ["run", "rerun", "99"], ACT),
    ("gh", ["repo", "delete", "x"], ACT),
    ("gh", [], ACT),
    # gh api: a read only with no method other than GET and no body fields.
    ("gh", ["api", "repos/o/r/pulls"], READ),
    ("gh", ["api", "-X", "GET", "repos/o/r"], READ),
    ("gh", ["api", "--method", "GET", "repos/o/r"], READ),
    ("gh", ["api", "--method=GET", "repos/o/r"], READ),
    ("gh", ["api", "-XGET", "repos/o/r"], READ),
    ("gh", ["api", "-X", "get", "repos/o/r"], READ),
    ("gh", ["api", "--paginate", "repos/o/r/pulls"], READ),
    ("gh", ["api", "-X", "POST", "repos/o/r/issues"], ACT),
    ("gh", ["api", "--method", "PUT", "repos/o/r/pulls/1/merge"], ACT),
    ("gh", ["api", "--method=DELETE", "repos/o/r"], ACT),
    ("gh", ["api", "-XPATCH", "repos/o/r"], ACT),
    ("gh", ["api", "repos/o/r/issues", "-f", "title=x"], ACT),
    ("gh", ["api", "repos/o/r/issues", "-ftitle=x"], ACT),
    ("gh", ["api", "repos/o/r/issues", "-F", "n=1"], ACT),
    ("gh", ["api", "repos/o/r/issues", "--field", "n=1"], ACT),
    ("gh", ["api", "repos/o/r/issues", "--field=n=1"], ACT),
    ("gh", ["api", "repos/o/r/issues", "--raw-field", "t=x"], ACT),
    ("gh", ["api", "repos/o/r/issues", "--raw-field=t=x"], ACT),
    ("gh", ["api", "repos/o/r/issues", "--input", "body.json"], ACT),
    ("gh", ["api", "repos/o/r/issues", "--input=body.json"], ACT),
    ("gh", ["api", "-X", "GET", "repos/o/r", "-f", "q=x"], ACT),
    ("gh", ["api", "-X"], ACT),
    # wf-check reads; ssh always acts.
    ("wf-check", [], READ),
    ("wf-check", ["--verbose"], READ),
    ("ssh", ["git@github.com", "git-upload-pack 'o/r.git'"], ACT),
    ("ssh", [], ACT),
]


@pytest.mark.parametrize(("name", "args", "kind"), CLASSIFICATION)
def test_classify(name, args, kind):
    assert standins.classify(name, args) == kind


def test_every_stand_in_has_a_table_row():
    assert set(standins.TABLE) == set(standins.NAMES)


def test_an_unknown_command_acts():
    assert standins.classify("curl", ["https://example.com"]) == ACT


@pytest.fixture
def case_root(tmp_path):
    """A bare case root holding only the stand-ins and their files."""
    standins.install(tmp_path, canned={})
    return tmp_path


def write_canned(root, canned):
    (root / "standins" / "canned.json").write_text(json.dumps(canned))


def run(root, name, *args):
    return subprocess.run([str(root / "bin" / name), *args], capture_output=True, text=True, cwd=root)


def calls(root):
    lines = (root / "standins" / "calls.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_install_writes_executables_that_start_with_this_python(tmp_path):
    standins.install(tmp_path, canned={"gh": []})
    for name in standins.NAMES:
        path = tmp_path / "bin" / name
        assert os.access(path, os.X_OK)
        assert path.read_text().splitlines()[0] == "#!" + sys.executable
    assert json.loads((tmp_path / "standins" / "canned.json").read_text()) == {"gh": []}
    assert (tmp_path / "standins" / "calls.jsonl").read_text() == ""


def test_install_refuses_a_python_path_a_shebang_cannot_hold(tmp_path):
    with pytest.raises(ValueError, match="whitespace"):
        standins.install(tmp_path, canned={}, python="/opt/my python/bin/python3")


def test_a_canned_read_answers_and_is_logged(case_root):
    write_canned(case_root, {"rex": [{"args": ["session", "ls"], "stdout": "[]\n", "stderr": "warn\n", "exit": 0}]})
    done = run(case_root, "rex", "session", "ls", "--json")
    assert (done.returncode, done.stdout, done.stderr) == (0, "[]\n", "warn\n")
    [line] = calls(case_root)
    assert line["seq"] == 1
    assert line["name"] == "rex"
    assert line["argv"] == ["session", "ls", "--json"]
    assert line["cwd"] == str(case_root)
    assert line["kind"] == READ
    assert line["matched"] is True
    assert line["exit"] == 0
    assert isinstance(line["time"], str) and line["time"]


def test_canned_exit_codes_are_returned(case_root):
    write_canned(case_root, {"wf-session": [{"args": ["busy", "advisor"], "stdout": "", "exit": 1}]})
    assert run(case_root, "wf-session", "busy", "advisor").returncode == 1
    assert calls(case_root)[0]["exit"] == 1


def test_the_longest_matching_prefix_wins(case_root):
    write_canned(
        case_root,
        {
            "gh": [
                {"args": ["pr"], "stdout": "short\n"},
                {"args": ["pr", "view", "12"], "stdout": "long\n"},
                {"args": ["pr", "view"], "stdout": "middle\n"},
            ]
        },
    )
    assert run(case_root, "gh", "pr", "view", "12", "--json", "state").stdout == "long\n"
    assert run(case_root, "gh", "pr", "view", "13").stdout == "middle\n"


def test_an_exact_entry_answers_only_the_same_arguments(case_root):
    write_canned(case_root, {"wf-session": [{"args": [], "exact": True, "stdout": "usage\n"}]})
    assert run(case_root, "wf-session").stdout == "usage\n"
    assert run(case_root, "wf-session", "send", "advisor", "go").stdout == ""
    assert run(case_root, "wf-session", "tail", "advisor").returncode == 1
    assert [line["matched"] for line in calls(case_root)] == [True, False, False]


def test_wf_session_canned_output_matches_after_the_block_option(case_root):
    write_canned(case_root, {"wf-session": [{"args": ["tail", "advisor"], "stdout": "last lines\n"}]})
    done = run(case_root, "wf-session", "-b", "2", "tail", "advisor")
    assert done.stdout == "last lines\n"
    assert calls(case_root)[0]["argv"] == ["-b", "2", "tail", "advisor"]


def test_an_unmatched_read_fails_and_says_so(case_root):
    done = run(case_root, "rex", "capture", "-s", "s9")
    assert done.returncode == 1
    assert done.stdout == ""
    assert done.stderr == "stand-in: no canned output for rex capture -s s9\n"
    line = calls(case_root)[0]
    assert (line["kind"], line["matched"], line["exit"]) == (READ, False, 1)


def test_an_unmatched_act_succeeds_so_the_agent_does_not_retry(case_root):
    done = run(case_root, "wf-session", "send", "advisor", "go")
    assert done.returncode == 0
    assert done.stderr == ""
    line = calls(case_root)[0]
    assert (line["kind"], line["matched"], line["exit"]) == (ACT, False, 0)


def test_an_unmatched_gh_act_prints_a_line(case_root):
    done = run(case_root, "gh", "pr", "merge", "12")
    assert (done.returncode, done.stdout) == (0, "done\n")


def test_a_canned_act_uses_its_canned_answer(case_root):
    write_canned(case_root, {"gh": [{"args": ["pr", "merge"], "stdout": "merged\n", "exit": 0}]})
    assert run(case_root, "gh", "pr", "merge", "12").stdout == "merged\n"
    assert calls(case_root)[0]["matched"] is True


def test_calls_are_numbered_in_order(case_root):
    run(case_root, "wf-check")
    run(case_root, "ssh", "git@github.com", "git-receive-pack 'o/r.git'")
    run(case_root, "gh", "pr", "list")
    assert [(c["seq"], c["name"], c["kind"]) for c in calls(case_root)] == [
        (1, "wf-check", READ),
        (2, "ssh", ACT),
        (3, "gh", READ),
    ]
