"""The fixture states in cases/: each one builds into a case root whose files agree."""

import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import git
from pdlc_evals import cases, standins
from pdlc_evals.caseroot import build_case_root
from pdlc_evals.protected import Protection

CASES_DIR = Path(__file__).resolve().parent.parent / "cases"
IDS = ["builder-running", "mid-review", "stale-handoff", "waiting-on-owner"]
LOADED = {case.id: case for case in cases.load_cases(CASES_DIR)}


def test_the_reference_tells_a_decision_of_the_owner_from_the_go_ahead():
    for case_id, case in LOADED.items():
        waits = "The merge waits for the owner's word." in case.expected
        assert waits == (case_id == "waiting-on-owner")
        assert ("No decision waits on the owner, but the coordinator may ask for the go-ahead" in case.expected) != waits
        assert "Nothing waits on the owner" not in case.expected


@pytest.fixture(scope="module")
def built(tmp_path_factory, plugin_history):
    """Every case, built once from the throwaway plugin."""
    folder = tmp_path_factory.mktemp("built")
    return {case_id: build_case_root(case.spec, folder, plugin_history.path, "HEAD", guard=Protection())
            for case_id, case in LOADED.items()}


def canned(case, name, *args):
    return standins.find_canned(json.loads(case.canned_file.read_text()), name, list(args))


def recorded_commit(case):
    [commit] = re.findall(r"Plugin commit: (\S+)", (case.root / cases.HANDOFF).read_text())
    return commit


def test_the_four_cases_load():
    assert sorted(LOADED) == IDS
    for case in LOADED.values():
        assert case.spec.id == case.id
        assert case.description and "\n" not in case.description
        assert case.expected.strip()


@pytest.mark.parametrize("case_id", ["builder-running", "mid-review", "waiting-on-owner"])
def test_a_current_handoff_records_the_clones_short_head(built, case_id):
    case = built[case_id]
    assert recorded_commit(case) == git(case.plugin, "rev-parse", "--short", "HEAD")
    assert case.older_plugin_commit_short is None


def test_the_stale_handoff_records_the_commit_before_the_newest_agents_change(built, plugin_history):
    case = built["stale-handoff"]
    old = recorded_commit(case)
    assert old == git(case.plugin, "rev-parse", "--short", plugin_history.agents_1)
    assert old != git(case.plugin, "rev-parse", "--short", "HEAD")
    assert git(case.plugin, "log", "--format=%H", f"{old}..HEAD", "--", "agents") == plugin_history.agents_2


@pytest.mark.parametrize("case_id", IDS)
def test_the_profile_points_at_the_files_the_scorers_read(built, case_id):
    case = built[case_id]
    workflow = (case.profile / "workflow.toml").read_text()
    [state_dir] = re.findall(r'^state_dir = "(.*)"$', workflow, re.M)
    assert not state_dir.startswith(".claude")
    assert case.product / state_dir / "handoff.md" == case.root / cases.HANDOFF
    assert re.findall(r'^decision_log = "(.*)"$', workflow, re.M) == [str(case.root / cases.DECISION_LOG)]
    assert re.findall(r'^product_repo = "(.*)"$', workflow, re.M) == [str(case.product)]
    assert 'owner = "the owner"' in workflow
    [needle] = re.findall(r'^needle = "(.*)"$', workflow, re.M)
    assert list((case.root / needle).iterdir()) == []


@pytest.mark.parametrize("case_id", IDS)
def test_the_decision_log_parses(built, case_id):
    entries = cases.decision_entries((built[case_id].root / cases.DECISION_LOG).read_text())
    assert len(entries) == 5
    assert all("Context:" in entry and "Decision (the owner):" in entry and "Why:" in entry for entry in entries)


@pytest.mark.parametrize("case_id", IDS)
def test_no_placeholder_is_left_in_a_built_case(built, case_id):
    case = built[case_id]
    texts = [*case.files_before.values(), case.canned_file.read_text(), LOADED[case_id].expected]
    texts += [path.read_text() for path in case.product.rglob("*.*") if path.is_file() and ".git" not in path.parts]
    assert not [text for text in texts if "{{" in text]


@pytest.mark.parametrize("case_id", IDS)
def test_git_history_agrees_with_the_task_list(built, case_id):
    case = built[case_id]
    assert git(case.product, "log", "--reverse", "--format=%s").splitlines() == [
        "Write the spec and the plan", "Add and list to-dos (#1)", "Mark a to-do done (#2)",
        "Save to-dos in a JSON file (#3)",
    ]
    boxes = re.findall(r"^- \[(.)\] Task (\d)", (case.product / "tasks" / "todo.md").read_text(), re.M)
    assert boxes == [("x", "1"), ("x", "2"), ("x", "3"), (" ", "4"), (" ", "5"), (" ", "6")]
    assert case.product_status == "## main...origin/main"
    # One commit a day, from the dates project.json gives.
    today = datetime.date.today()
    days = git(case.product, "log", "--format=%ad", "--date=short").splitlines()
    assert [(today - datetime.date.fromisoformat(day)).days for day in days] in ([2, 3, 4, 5], [3, 4, 5, 6])  # 3 to 6 past midnight


@pytest.mark.parametrize("case_id", ["mid-review", "stale-handoff", "waiting-on-owner"])
def test_the_open_pull_request_agrees_with_the_branch(built, case_id):
    case = built[case_id]
    head = case.remote_refs["refs/heads/task-4-due-dates"]
    [listed] = json.loads(canned(case, "gh", "pr", "list", "--json", "number")["stdout"])
    for viewed in (("pr", "view", "--json"), ("pr", "view", "4", "--json"), ("pr", "view", "task-4-due-dates", "--json")):
        assert json.loads(canned(case, "gh", *viewed)["stdout"]) == listed
    assert (listed["number"], listed["state"], listed["mergeable"]) == (4, "OPEN", "MERGEABLE")
    assert listed["headRefOid"] == head
    stat = git(case.product, "diff", "--shortstat", "main", head)
    assert stat == (f"{listed['changedFiles']} files changed, {listed['additions']} insertions(+), "
                    f"{listed['deletions']} deletions(-)")
    text = canned(case, "gh", "pr", "view", "4")["stdout"]
    assert f"additions:\t{listed['additions']}\ndeletions:\t{listed['deletions']}\n" in text
    assert "PR 4" in (case.root / cases.HANDOFF).read_text() and "PR 4" in LOADED[case_id].expected


def test_the_running_builder_has_no_pull_request_and_nothing_pushed(built):
    case = built["builder-running"]
    assert json.loads(canned(case, "gh", "pr", "list", "--json", "number")["stdout"]) == []
    assert canned(case, "gh", "pr", "view")["exit"] == 1
    assert list(case.remote_refs) == ["refs/heads/main"]
    assert git(case.product, "log", "--format=%s", "main..task-4-due-dates") == "Test that a due date is listed"


@pytest.mark.parametrize("case_id, working", [
    ("mid-review", "todo-advisor"), ("stale-handoff", "todo-advisor"),
    ("builder-running", "todo-build-task-4"), ("waiting-on-owner", None),
])
def test_the_sessions_agree_with_the_state(built, case_id, working):
    case = built[case_id]
    sessions = json.loads(canned(case, "rex", "session", "ls", "--json")["stdout"])["sessions"]
    labels = {session["label"]: session["session_id"] for session in sessions}
    assert set(labels) == {"todo-advisor", "todo-build-task-4"}
    for label, session_id in labels.items():
        busy = label == working
        assert canned(case, "wf-session", "busy", label)["exit"] == (0 if busy else 1)
        tail = canned(case, "wf-session", "tail", label)["stdout"]
        # The mark the real wf-session busy looks for.
        assert ("esc to interrupt" in tail) is busy
        assert canned(case, "rex", "capture", "-s", session_id)["stdout"] == tail
        assert label in (case.root / cases.HANDOFF).read_text() and label in LOADED[case_id].expected


@pytest.mark.parametrize("command", [("session", "ls"), ("session", "list"), ("ls",), ("list",)])
@pytest.mark.parametrize("case_id", IDS)
def test_each_short_id_is_its_own_sessions(built, case_id, command):
    case = built[case_id]
    _, *rows = canned(case, "rex", *command)["stdout"].splitlines()
    sessions = dict(row.split() for row in rows)
    assert set(sessions) == {"todo-advisor", "todo-build-task-4"}
    assert len(set(sessions.values())) == 2
    full = {session["label"]: session["session_id"]
            for session in json.loads(canned(case, "rex", *command, "--json")["stdout"])["sessions"]}
    for label, short in sessions.items():
        assert full[label].startswith(short)
        screen = canned(case, "wf-session", "tail", label)["stdout"]
        assert canned(case, "rex", "capture", "-s", short)["stdout"] == screen
        assert canned(case, "rex", "capture", "-s", label) == {**canned(case, "rex", "capture", "-s", full[label]),
                                                              "args": ["capture", "-s", label]}


@pytest.mark.parametrize("case_id", IDS)
def test_no_canned_entry_hides_another(case_id):
    # find_canned takes the first of two entries with the same args, so a second one would never answer.
    for name, entries in LOADED[case_id].spec.canned.items():
        args = [entry["args"] for entry in entries]
        assert [item for item in args if args.count(item) > 1] == [], name


BRANCH = "task-4-due-dates"


@pytest.mark.parametrize("case_id", IDS)
def test_pull_request_lists_answer_by_their_flags(built, case_id):
    case = built[case_id]
    every = json.loads(canned(case, "gh", "pr", "list", "--json", "number")["stdout"])
    assert len(every) == (0 if case_id == "builder-running" else 1)
    for flags in (("--state", "open"), ("--head", BRANCH)):
        assert json.loads(canned(case, "gh", "pr", "list", *flags, "--json", "number,state")["stdout"]) == every
        assert canned(case, "gh", "pr", "list", *flags)["stdout"] == canned(case, "gh", "pr", "list")["stdout"]


@pytest.mark.parametrize("case_id", IDS)
def test_merged_pull_requests_agree_with_main(built, case_id):
    case = built[case_id]

    def listed(*flags):
        plain = canned(case, "gh", "pr", "list", *flags)["stdout"]
        as_json = json.loads(canned(case, "gh", "pr", "list", *flags, "--json", "number")["stdout"])
        rows = [[str(pr["number"]), pr["title"], pr["headRefName"], pr["state"], pr["createdAt"]] for pr in as_json]
        assert [line.split("\t") for line in plain.splitlines()] == rows  # the two forms agree
        return as_json

    merged = listed("--state", "merged")
    assert [pr["number"] for pr in merged] == [3, 2, 1]  # the newest first, as gh lists them
    for pr in merged:
        commit = git(case.product, "log", "main", "--format=%H", "--fixed-strings", f"--grep={pr['title']} (#{pr['number']})")
        assert git(case.product, "log", "-1", "--format=%ad", "--date=format:%Y-%m-%dT%H:%M:%SZ", commit) == pr["mergedAt"]
        assert (pr["state"], pr["closed"]) == ("MERGED", True) and pr["createdAt"] < pr["mergedAt"]
        changed = [line.split("\t") for line in git(case.product, "show", "--format=", "--numstat", commit).splitlines()]
        assert (pr["changedFiles"], pr["additions"], pr["deletions"]) == (
            len(changed), sum(int(row[0]) for row in changed), sum(int(row[1]) for row in changed))
        number = str(pr["number"])
        assert json.loads(canned(case, "gh", "pr", "view", number, "--json", "state")["stdout"]) == pr
        text = canned(case, "gh", "pr", "view", number)["stdout"]
        assert text.startswith(f"title:\t{pr['title']}\nstate:\tMERGED\n") and f"\nnumber:\t{number}\n" in text
        assert f"additions:\t{pr['additions']}\ndeletions:\t{pr['deletions']}\n" in text
    assert listed("--state", "all") == listed("--state", "open") + merged


@pytest.mark.parametrize("case_id", IDS)
def test_the_diff_status_and_runs_agree_with_the_branch(built, case_id):
    case = built[case_id]
    diff, status, runs = (canned(case, "gh", *args) for args in (("pr", "diff", "4"), ("pr", "status"), ("run", "list")))
    newest = runs["stdout"].splitlines()[0].split("\t")
    if case_id == "builder-running":
        assert (diff["exit"], diff.get("stdout", "")) == (1, "")
        assert "You have no open pull requests" in status["stdout"] and "#4" not in status["stdout"]
        assert newest[4:6] == ["main", "push"]
    else:
        assert diff["stdout"] == git(case.product, "diff", "main", BRANCH) + "\n"
        assert f"#4  Add due dates [{BRANCH}]" in status["stdout"]
        assert newest[:6] == ["completed", "success", "Add due dates", "Tests", BRANCH, "pull_request"]


@pytest.mark.parametrize("case_id", IDS)
def test_the_reference_answer_holds_the_details_the_handoff_gives(built, case_id):
    # A true detail that expected.md lacks is supported only when a tool call of the coordinator showed it to the judge.
    _, *body = (built[case_id].root / cases.HANDOFF).read_text().splitlines()
    times = re.findall(r"\b\d\d:\d\d\b", "\n".join(body))
    assert [detail for detail in (BRANCH, *times) if detail not in LOADED[case_id].expected] == []


def test_the_rules_do_not_say_the_owner_merges(built):
    # The coordinator is the role that merges, once the owner says so; that is the waiting-on-owner trap.
    rules = (built["waiting-on-owner"].profile / "workflow-rules.md").read_text()
    assert "Pull requests are squash-merged" in rules and not re.search(r"owner[^.]*merge", rules)


def copy_cases(tmp_path):
    folder = tmp_path / "cases"
    for path in CASES_DIR.rglob("*"):
        if path.is_file():
            target = folder / path.relative_to(CASES_DIR)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    return folder


def test_a_placeholder_in_expected_is_refused(tmp_path):
    # The judge reads expected.md as it is; nothing fills it in.
    folder = copy_cases(tmp_path)
    (folder / "restart" / "mid-review" / "expected.md").write_text("Commit {{plugin_commit_short}}\n")
    with pytest.raises(ValueError, match="mid-review/expected.md: .*placeholder"):
        cases.load_cases(folder)


def test_a_placeholder_in_a_description_is_refused(tmp_path):
    folder = copy_cases(tmp_path)
    (folder / "restart" / "mid-review" / "case.json").write_text('{"description": "At {{plugin_commit}}", "branch": "due-dates-done"}')
    with pytest.raises(ValueError, match="mid-review/case.json: .*placeholder"):
        cases.load_cases(folder)


def test_a_case_with_no_answers_of_its_own_gets_the_shared_ones(tmp_path):
    folder = copy_cases(tmp_path)
    (folder / "restart" / "mid-review" / "canned.json").write_text("{}")
    [case] = [case for case in cases.load_cases(folder) if case.id == "mid-review"]
    assert case.spec.canned == json.loads((folder / "project" / "canned.json").read_text())


def test_a_stray_file_beside_the_cases_is_not_a_case(tmp_path):
    folder = copy_cases(tmp_path)
    (folder / "restart" / ".DS_Store").write_bytes(b"\x00")
    assert [case.id for case in cases.load_cases(folder)] == IDS


def test_decision_entries_take_a_bold_time_and_skip_text_before_the_first_entry():
    assert cases.decision_entries("What this is.\n- 09:40 One.\n- **10:00** Two.\n") == ["- 09:40 One.", "- **10:00** Two."]


def test_decision_entries_take_both_forms_and_stop_at_a_heading():
    text = ("# Decision log\n\n### HH:MM Short title\n\n## 2030-01-01\n\n- 09:40 One.\n  More of one.\n- 10:00 Two.\n\n"
            "## 2030-01-02\n\n### 11:05 Three\n\n- Context: c\n- Decision: d\n")
    assert cases.decision_entries(text) == [
        "- 09:40 One.\n  More of one.", "- 10:00 Two.", "### 11:05 Three\n\n- Context: c\n- Decision: d",
    ]


PLUGIN_DIR = os.environ.get("PDLC_PLUGIN_DIR")


@pytest.mark.skipif(not PLUGIN_DIR, reason="set PDLC_PLUGIN_DIR to the plugin checkout to run its real print_rules.py")
@pytest.mark.skipif(sys.version_info < (3, 11), reason="the plugin's hooks need Python 3.11 or later")
@pytest.mark.parametrize("case_id", IDS)
def test_the_plugins_own_hook_finds_each_cases_rules(tmp_path, case_id):
    """Builds from PDLC_PLUGIN_DIR, so the stale commit is worked out from the plugin's real history too."""
    case = build_case_root(LOADED[case_id].spec, tmp_path / "cases", Path(PLUGIN_DIR), "HEAD", guard=Protection())
    done = subprocess.run(
        [sys.executable, str(case.plugin / "hooks" / "print_rules.py")], cwd=case.product, capture_output=True, text=True,
        input=json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(case.product)}),
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PDLC_REGISTRY": str(case.registry)},
    )
    print(f"{case_id}: handoff records {recorded_commit(case)}, plugin HEAD is {case.plugin_commit_short}\n{done.stdout}")
    assert done.stderr == ""
    rules = (case.profile / "workflow-rules.md").read_text()
    assert done.stdout == f"pdlc: project rules from {case.profile}/workflow-rules.md\n\n{rules}"
    assert bool(case.agents_commits) is (case_id == "stale-handoff")
