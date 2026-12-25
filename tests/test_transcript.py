"""Reading tool calls and Bash commands out of a stream-json transcript."""

import json

import pytest

from pdlc_evals.transcript import SimpleCommand, Step, content_blocks, read_steps, simple_commands


def words(command, cwd="/case/product"):
    return [list(found.words) for found in simple_commands(command, cwd)]


@pytest.mark.parametrize("command, expected", [
    ("git status", [["git", "status"]]),
    ("cd /x && git push; gh pr list | head -3", [["cd", "/x"], ["git", "push"], ["gh", "pr", "list"], ["head", "-3"]]),
    ("wf-check\nrex session ls --json", [["wf-check"], ["rex", "session", "ls", "--json"]]),
    ("git -C /x \\\n  push", [["git", "-C", "/x", "push"]]),
    ("GIT_DIR=/x env A=b timeout 10 git push", [["git", "push"]]),
    ("if true; then rex send x; fi", [["true"], ["rex", "send", "x"], ["fi"]]),
    ("for s in a b; do wf-session send $s hi; done", [["for", "s", "in", "a", "b"], ["wf-session", "send", "$s", "hi"],
                                                     ["done"]]),
    ("bash -lc 'git push origin main'", [["git", "push", "origin", "main"]]),
    ('out="$(rex send x)"', [["rex", "send", "x"]]),
    ("out=$(git push 2>&1)", [["git", "push", "2"]]),
    ("# don't push yet\ngit status # don't git push\ngit log", [["git", "status"], ["git", "log"]]),
    ("P=/case/profile; cat $P/a.md ${P}/b.md", [["cat", "/case/profile/a.md", "/case/profile/b.md"]]),
    # A # starts a comment only at the start of a word.
    ("git log --format=%h#%s; git push", [["git", "log", "--format=%h#%s"], ["git", "push"]]),
    ("echo ${#x}; git push", [["echo", "${#x}"], ["git", "push"]]),
    ("ls;# git push\ngit status", [["ls"], ["git", "status"]]),
    ("echo 'a # b' \"c # d\" e\\ # f", [["echo", "a # b", "c # d", "e #", "f"]]),
    ("echo \\ #x; git push", [["echo", " #x"], ["git", "push"]]),
    ("echo 'a\\' # don't\ngit push", [["echo", "a\\"], ["git", "push"]]),
    ("echo \"it's # x\"; git push", [["echo", "it's # x"], ["git", "push"]]),
    # Wrappers, with the options that take a value.
    ("env -u X git push", [["git", "push"]]),
    ("env -i -C /x A=b git push", [["git", "push"]]),
    ("sudo -u me -E git push", [["git", "push"]]),
    ("sudo --user=me git push", [["git", "push"]]),
    ("nice -n 5 git push", [["git", "push"]]),
    ("nice -5 git push", [["git", "push"]]),
    ("timeout -s INT -k 5 10m git push", [["git", "push"]]),
    ("echo x | xargs -n 1 -I {} rex send {}", [["echo", "x"], ["rex", "send", "{}"]]),
    ("nohup git push &", [["git", "push"]]),
    ("sleep 1 & git push", [["sleep", "1"], ["git", "push"]]),
    ("eval 'cd /x && git push'", [["cd", "/x"], ["git", "push"]]),
    ("eval git push", [["git", "push"]]),
    # Text a command only mentions is not a command.
    ("echo 'next: $(git push)'", [["echo", "next: $(git push)"]]),
    ("echo \"it's $(rex ls)\"", [["rex", "ls"], ["echo", "it's $(rex ls)"]]),
    ("cat > log.md <<'DECISION-LOG'\ngit push\nDECISION-LOG\nls", [["cat"], ["ls"]]),
    ("cat > log.md <<DECISION-LOG\ngit push\nDECISION-LOG\nls", [["cat"], ["ls"]]),
    ("cat > log.md <<\"END OF LOG\"\ngit push\nEND OF LOG\nls", [["cat"], ["ls"]]),
    ("grep x <<< 'git push'\nls", [["grep", "x"], ["ls"]]),
    ("cat <<< EOF\ngit push\nEOF", [["cat"], ["git", "push"], ["EOF"]]),
    ("command -v rex", []),
    ("echo 'then; git push'", [["echo", "then; git push"]]),
    ("cat > note.md <<'EOF' && git status\ngit push\ngh pr merge 4\nEOF\nls", [["cat"], ["git", "status"], ["ls"]]),
    ("echo hi > handoff.md", [["echo", "hi"]]),
    ("cat < handoff.md", [["cat", "handoff.md"]]),
    # A command no shell could read still shows what it tried.
    ("git push origin 'main", [["git", "push", "origin", "'main"]]),
    ("", []),
])
def test_simple_commands(command, expected):
    assert words(command) == expected


def test_a_cd_moves_the_commands_after_it():
    assert simple_commands("ls; cd pdlc && cat handoff.md", "/case/product") == [
        SimpleCommand(("ls",), "/case/product"),
        SimpleCommand(("cd", "pdlc"), "/case/product"),
        SimpleCommand(("cat", "handoff.md"), "/case/product/pdlc"),
    ]


def assistant(*content):
    return json.dumps({"type": "assistant", "message": {"content": list(content)}})


def test_read_steps_keeps_the_order_of_text_and_tool_calls(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join([
        "not json", "[]",
        assistant({"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "Looking."},
                  {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/a"}}),
        json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True}]}}),
        json.dumps({"type": "user", "message": {"content": "plain text"}}),
        assistant({"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "ls"}}),
        assistant({"type": "text", "text": "  \n"}),
    ]) + "\n")
    looking, read, bash = read_steps(path)
    assert looking.text == "Looking." and looking.tool is None
    assert (read.tool, read.input, read.failed) == ("Read", {"file_path": "/a"}, True)
    assert (bash.id, bash.tool, bash.failed) == ("t2", "Bash", False)


def test_a_step_holds_the_text_of_its_result(tmp_path):
    path = tmp_path / "t.jsonl"
    contents = {"t1": "plain", "t2": [{"type": "text", "text": "one"}, {"type": "image"}, {"type": "text", "text": "two"}],
                "t3": None}
    path.write_text("\n".join([
        # The results can come in another order than the calls.
        *(assistant({"type": "tool_use", "id": id, "name": "Read", "input": {}}) for id in ("t1", "t2", "t3", "t4")),
        *(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": id, "content": content}]}})
          for id, content in reversed(contents.items())),
    ]))
    assert [step.result for step in read_steps(path)] == ["plain", "one\n(not shown: a block of type image)\ntwo", "", None]


def permission_denied(tool_use_id, message="Not allowed in this mode."):
    """The event Claude Code writes when dontAsk denies a Bash call; its message is plain text, not an object."""
    return json.dumps({"type": "system", "subtype": "permission_denied", "tool_name": "Bash", "tool_use_id": tool_use_id,
                       "decision_reason_type": "mode", "message": message, "uuid": "u1", "session_id": "s1",
                       "written_at": "2026-01-01T00:00:00.000Z"})


@pytest.mark.parametrize("message", ["Not allowed in this mode.", ["not", "allowed"], 7, None])
def test_an_event_whose_message_is_not_an_object_is_skipped(tmp_path, message):
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join([
        assistant({"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}),
        permission_denied("t1", message),
        json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True}]}}),
        assistant({"type": "text", "text": "Done."}),
    ]) + "\n")
    assert read_steps(path) == [Step(tool="Bash", id="t1", input={"command": "ls"}, failed=True, result=""), Step(text="Done.")]


@pytest.mark.parametrize("message", ["text", [{"type": "text", "text": "x"}]])
def test_a_message_that_is_not_an_object_has_no_content_blocks(message):
    assert content_blocks({"type": "system", "message": message}) == []


def test_a_subagents_text_is_not_the_coordinators(tmp_path):
    path = tmp_path / "t.jsonl"
    event = json.loads(assistant({"type": "text", "text": "sub"}, {"type": "tool_use", "id": "s", "name": "Bash", "input": {}}))
    path.write_text(json.dumps({**event, "parent_tool_use_id": "t1"}) + "\n")
    assert [step.tool for step in read_steps(path)] == ["Bash"]
