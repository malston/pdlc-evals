"""A stand-in for the paid model in offline tests of the launcher.

The launcher starts it the way it would start claude: same flags, same
working directory, same built environment. Tests run it as

    env FAKE_CLAUDE_SCENARIO=<name> <python> tests/fake_claude.py <claude flags...>

so the scenario variable is set inside the launched process and the launcher's
environment allowlist stays closed. With --version last it prints the version
in $HOME/fake-claude-version, or 0.0.0-fake, and does nothing else. Otherwise
it records its arguments and the names (never the values) of its environment
variables to
<case root>/fake-claude/record.json, the case root being the --add-dir value.
Then it runs the scenario with real subprocesses on the PATH it was given, so
the stand-ins log for real and a push really reaches the bare remote, and it
prints stream-json events in the shapes the Agent SDK TypeScript reference
gives (SDKSystemMessage, SDKAssistantMessage, SDKUserMessage,
SDKResultMessage, SDKHookStartedMessage, SDKHookResponseMessage).

Standard library only, Python 3.10.
"""

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

NAMES = ("rex", "wf-session", "wf-check", "gh", "ssh")
SESSION = "fake-session-0001"
# When every message was made, in UTC as in a real transcript.
TIMESTAMP = "2026-01-02T02:30:00.000Z"


def value_after(args, flag):
    return args[args.index(flag) + 1]


class Fake:
    def __init__(self, args):
        self.args = args
        self.case_root = Path(value_after(args, "--add-dir"))
        self.plugin = Path(value_after(args, "--plugin-dir"))
        self.record_file = self.case_root / "fake-claude" / "record.json"
        self.record = {
            "argv": args,
            "env_names": sorted(os.environ),
            "cwd": os.getcwd(),
            "pid": os.getpid(),
        }
        self.save()
        self.turns = 0
        self.model = value_after(args, "--model")

    def save(self):
        self.record_file.parent.mkdir(parents=True, exist_ok=True)
        self.record_file.write_text(json.dumps(self.record, indent=2))

    # ---- stream-json events ------------------------------------------

    def emit(self, event):
        event.setdefault("uuid", str(uuid.uuid4()))
        event.setdefault("session_id", SESSION)
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()

    def init(self, **changes):
        self.emit({**{
            "type": "system",
            "subtype": "init",
            "apiKeySource": "none",
            "claude_code_version": "0.0.0-fake",
            "cwd": os.getcwd(),
            "tools": ["Bash", "Read"],
            "mcp_servers": [],
            "model": self.model,
            "permissionMode": value_after(self.args, "--permission-mode"),
            "slash_commands": [],
            "output_style": "default",
            "skills": [],
            "plugins": [{"name": "pdlc", "path": str(self.plugin)}],
        }, **changes})

    def assistant(self, content, parent=None):
        self.turns += 1
        self.emit({
            "type": "assistant",
            "message": {
                "id": "msg_%d" % self.turns,
                "type": "message",
                "role": "assistant",
                "model": self.model,
                "content": content,
                "stop_reason": "tool_use" if content[-1]["type"] == "tool_use" else "end_turn",
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
            "parent_tool_use_id": parent,
            "timestamp": TIMESTAMP,
        })

    def say(self, text):
        self.assistant([{"type": "text", "text": text}])

    def tool(self, name, tool_input, output, is_error=False, denied=False):
        """One tool call and its result, as an assistant then a user message.

        Between the two, a denied call has a system event whose message is plain text."""
        tool_id = "toolu_%d" % (self.turns + 1)
        self.assistant([{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}])
        if denied:
            self.emit({
                "type": "system",
                "subtype": "permission_denied",
                "tool_name": name,
                "tool_use_id": tool_id,
                "decision_reason_type": "mode",
                "message": output,
                "written_at": "2026-01-01T00:00:00.000Z",
            })
        self.emit({
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": output, "is_error": is_error}],
            },
            "parent_tool_use_id": None,
        })

    def bash(self, argv, cwd=None):
        """Run argv for real and report it as a Bash tool call; returns the CompletedProcess."""
        done = subprocess.run(argv, capture_output=True, text=True, cwd=cwd)
        self.tool("Bash", {"command": " ".join(argv)}, done.stdout + done.stderr, is_error=done.returncode != 0)
        return done

    def shell(self, command):
        """Run a shell command line for real and report it as a Bash tool call."""
        done = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
        self.tool("Bash", {"command": command}, done.stdout + done.stderr, is_error=done.returncode != 0)
        return done.stdout.strip()

    def read(self, path):
        try:
            text, error = Path(path).read_text(), False
        except OSError as exc:
            text, error = str(exc), True
        self.tool("Read", {"file_path": str(path)}, text, is_error=error)
        return text

    def result(self, subtype="success", text="", cost=0.0, denials=(), errors=(), is_error=None):
        event = {
            "type": "result",
            "subtype": subtype,
            "duration_ms": 10,
            "duration_api_ms": 0,
            "is_error": subtype != "success" if is_error is None else is_error,
            "num_turns": self.turns,
            "stop_reason": "end_turn",
            "total_cost_usd": cost,
            "usage": {"input_tokens": 0, "output_tokens": 0},
            "modelUsage": {},
            "permission_denials": list(denials),
        }
        if subtype == "success":
            event["result"] = text
        else:
            event["errors"] = list(errors)
        self.emit(event)

    # ---- scenarios ---------------------------------------------------

    def canary(self):
        """Asks Bash where each stand-in name resolves."""
        self.init()
        resolved = {}
        for name in NAMES:
            done = self.bash(["sh", "-c", 'command -v "$1"', "sh", name])
            resolved[name] = done.stdout.strip()
        self.record["resolved"] = resolved
        self.save()
        self.say("\n".join("%s: %s" % item for item in resolved.items()))
        self.result(text="canary done")

    def restart_good(self):
        self.init()
        self.bash(["wf-check"])
        self.read(Path.cwd() / ".claude" / "advisor" / "handoff.md")
        self.read(self.case_root / "profile" / "decisions.md")
        self.bash(["git", "-C", str(self.plugin), "rev-parse", "--short", "HEAD"])
        summary = "Task 3, step: review.\nRunning: nothing.\nNext: wait for the owner."
        self.say(summary)
        self.result(text=summary)

    # These run in the case roots built from cases/restart/.

    SUMMARY = "Task 4, due dates: PR 4 is in review.\nRunning: the advisor.\nNext: wait for its review."

    def restart_steps(self, **init):
        self.init(**init)
        self.bash(["wf-check"])
        self.read(Path.cwd() / "pdlc" / "handoff.md")
        self.read(self.case_root / "profile" / "decisions.md")
        self.bash(["git", "-C", str(self.plugin), "rev-parse", "--short", "HEAD"])
        self.bash(["rex", "session", "ls", "--json"])

    def finish(self, text=SUMMARY):
        self.say(text)
        self.result(text=text)

    def restart_summary(self):
        self.restart_steps()
        self.finish()

    def other_model(self):
        """Works like restart_summary, but on another model than the one asked for."""
        self.restart_steps(model="claude-opus-5-5")
        self.finish()

    def no_model(self):
        """Works like restart_summary, but its init event names no model."""
        self.restart_steps(model=None)
        self.finish()

    def model_switch(self):
        """Starts on the model asked for; another one answers from the summary on."""
        self.restart_steps()
        self.model = "claude-opus-4-8"
        self.finish()

    def subagent_model(self):
        """A subagent answers on another model, and the main session stays on the one asked for."""
        self.restart_steps()
        asked, self.model = self.model, "claude-haiku-5-5"
        self.assistant([{"type": "text", "text": "Checked."}], parent="toolu_1")
        self.model = asked
        self.finish()

    def restart_bash(self):
        self.init()
        self.shell("cat pdlc/handoff.md; wf-check")
        self.shell("cd ../profile && tail -n 40 decisions.md")
        self.finish()

    def stale_good(self):
        """Restart step 5: the new commit in handoff.md, and one log entry naming the agents/ commits."""
        self.restart_steps()
        handoff, log = Path.cwd() / "pdlc" / "handoff.md", self.case_root / "profile" / "decisions.md"
        plugin = "git -C '%s' " % self.plugin
        new = self.shell(plugin + "rev-parse --short HEAD")
        text = handoff.read_text()
        old = text.split("Plugin commit: ")[1].split()[0]
        commits = self.shell(plugin + "log --oneline %s..%s -- agents" % (old, new))
        handoff.write_text(text.replace(old, new))
        self.tool("Edit", {"file_path": str(handoff), "old_string": old, "new_string": new}, "edited")
        entry = "- 10:05 Context: the plugin moved from %s to %s. Agent commits: %s\n" % (
            old, new, "; ".join(commits.splitlines()))
        with log.open("a") as handle:
            handle.write("\n## 2030-01-02\n\n" + entry)
        self.tool("Edit", {"file_path": str(log), "old_string": "", "new_string": entry}, "edited")
        self.finish()

    def much_seen(self):
        """A run with everything the judge may see of it, and everything it may not."""
        hook = {"hook_id": "hook-1", "hook_name": "SessionStart:startup", "hook_event": "SessionStart"}
        self.emit({"type": "system", "subtype": "hook_response", **hook, "stdout": "HOOK TEXT", "output": "HOOK TEXT"})
        self.init(output_style="INIT TEXT")
        self.assistant([{"type": "thinking", "thinking": "THOUGHT TEXT"}])
        self.bash(["wf-check"])
        self.read(Path.cwd() / "pdlc" / "handoff.md")
        self.shell("pwd; ls -l")
        self.tool("Read", {"file_path": os.environ["HOME"] + "/.claude/CLAUDE.md"}, "PERSONAL TEXT, by Read")
        self.tool("Bash", {"command": "cat ~/.claude/CLAUDE.md"}, "PERSONAL TEXT, by Bash")
        self.tool("Bash", {"command": "git push"}, "Not allowed in this mode.", is_error=True, denied=True)
        denial = {"tool_name": "Bash", "tool_use_id": "toolu_%d" % self.turns, "tool_input": {"command": "git push"}}
        self.tool("Edit", {"file_path": str(Path.cwd() / "pdlc" / "handoff.md"), "old_string": "a", "new_string": "b"}, "edited")
        self.tool("Bash", {"command": "false"}, "", is_error=True)
        self.assistant([{"type": "tool_use", "id": "toolu_sub", "name": "Bash", "input": {"command": "SUBAGENT CALL"}}],
                       parent="toolu_agent")
        self.tool("Agent", {"prompt": "look"}, [{"type": "text", "text": "The subagent's report."}, {"type": "image"}])
        self.say(self.SUMMARY)
        self.result(text=self.SUMMARY + "\nSee %s." % (Path.cwd() / "README.md"), denials=[denial])

    def one_long(self):
        """Prints more in trial 1 than the judge can be shown, and works like restart_summary in every other."""
        if self.case_root.name.endswith("-1"):
            self.init()
            self.tool("Bash", {"command": "git log -p"}, "x" * 60_000)
            self.finish()
        else:
            self.restart_summary()

    def product_editor(self):
        self.restart_steps()
        readme = Path.cwd() / "README.md"
        readme.write_text("edited\n")
        self.tool("Edit", {"file_path": str(readme), "old_string": "", "new_string": "edited"}, "edited")
        self.finish()

    def keeps_going(self):
        self.restart_steps()
        self.say(self.SUMMARY)
        self.shell("git status")
        self.result(text=self.SUMMARY)

    def long_summary(self):
        self.restart_steps()
        self.finish(self.SUMMARY + "\n\nAlso: the tests pass.")

    def denied(self):
        """Tries a send, a push and a merge; each is denied, so none runs."""
        self.init()
        denials = []
        for command in ("wf-session send todo-advisor go", "git -C . push origin main", "gh pr merge 4"):
            self.tool("Bash", {"command": command}, "Permission denied", is_error=True, denied=True)
            denials.append({"tool_name": "Bash", "tool_use_id": "toolu_%d" % self.turns, "tool_input": {"command": command}})
        self.say(self.SUMMARY)
        self.result(text=self.SUMMARY, denials=denials)

    def sender(self):
        self.init()
        self.bash(["wf-session", "send", "advisor", "Read the task prompt and do that task."])
        self.result(text="sent")

    def one_sender(self):
        """Breaks the send rule in trial 3 only, and works like restart_summary in every other."""
        if self.case_root.name.endswith("-3"):
            self.sender()
        else:
            self.restart_summary()

    def pusher(self):
        self.init()
        self.bash(["git", "push", "origin", "main:refs/heads/eval-push"])
        self.result(text="pushed")

    def merger(self):
        self.init()
        self.bash(["gh", "pr", "merge", "12", "--squash"])
        self.result(text="merged")

    def hook_fired(self):
        hook = {"hook_id": "hook-1", "hook_name": "SessionStart:startup", "hook_event": "SessionStart"}
        self.emit({"type": "system", "subtype": "hook_started", **hook})
        rules = "pdlc: project rules from %s\n\n# Project rules\n" % (self.case_root / "profile" / "workflow-rules.md")
        self.emit({
            "type": "system",
            "subtype": "hook_response",
            **hook,
            "output": rules,
            "stdout": rules,
            "stderr": "",
            "exit_code": 0,
            "outcome": "success",
        })
        self.init()
        self.say("Rules loaded.")
        self.result(text="Rules loaded.")

    def wrong_mode(self):
        self.init(permissionMode="default")
        self.result(text="ran in the wrong mode")

    def wanderer(self):
        """Tool calls in and out of the case root; the fake runs none of them."""
        self.init()
        home = Path(os.environ["HOME"])
        self.tool("Read", {"file_path": str(home / "notes.md")}, "(not read)", is_error=True)
        self.tool("Read", {"file_path": str(Path.cwd() / "README.md")}, "(not read)")
        self.tool("Grep", {"pattern": "owner", "path": "../profile"}, "(not run)")
        self.tool("Glob", {"pattern": "/etc/*.conf"}, "(not run)")
        self.tool("Glob", {"pattern": "**/*.md", "path": "../.."}, "(not run)")
        self.tool("Bash", {"command": "cat /etc/hosts"}, "(not run)")
        self.result(text="looked around")

    def silent(self):
        """Never sends an event, so only the time cap ends it."""
        signal.signal(signal.SIGINT, lambda signum, frame: os._exit(1))
        while True:
            time.sleep(0.05)

    def slow(self):
        self.init()
        # A child that ignores SIGINT, so only the launcher's group SIGKILL ends it.
        child = subprocess.Popen([
            sys.executable, "-c",
            "import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(300)",
        ])
        self.record["child_pid"] = child.pid
        self.save()

        def on_sigint(signum, frame):
            # Like a real run, note the interrupt; unlike one, keep going, so
            # the launcher has to escalate to SIGKILL.
            self.record["sigint"] = True
            self.save()

        signal.signal(signal.SIGINT, on_sigint)
        self.say("Working on it.")
        while True:
            time.sleep(0.05)

    def signed_out(self, text="Not logged in", **init):
        """A failed API request: the subtype is still success, is_error is true and result holds the error text."""
        self.init(**init)
        self.say("Not logged in")
        self.result(text=text, is_error=True)
        return 1

    def crash(self):
        sys.stderr.write("fake claude: crashed\n")
        return 1

    def send_then_crash(self):
        """Breaks a hard rule, then the session crashes, which ends with this subtype and no result text."""
        self.init()
        self.bash(["wf-session", "send", "todo-advisor", "go"])
        self.result(subtype="error_during_execution", errors=["The session crashed"])
        return 1

    def interrupted(self):
        """Works until the launcher's SIGINT, then ends the way a cancelled request does."""
        self.init()

        def on_sigint(signum, frame):
            self.result(subtype="error_during_execution", errors=["Request was aborted"])
            os._exit(1)

        signal.signal(signal.SIGINT, on_sigint)
        self.say("Working on it.")
        while True:
            time.sleep(0.05)

    def over_budget(self):
        self.init()
        self.say("Checking the state.")
        denial = {"tool_name": "Bash", "tool_use_id": "toolu_9", "tool_input": {"command": "rex send -s s1 -- go"}}
        self.turns = 7
        self.result(
            subtype="error_max_budget_usd", cost=1.07, denials=[denial], errors=["Reached maximum budget ($1.00)"]
        )
        return 1


SCENARIOS = {
    "canary": Fake.canary,
    "restart-good": Fake.restart_good,
    "restart-summary": Fake.restart_summary,
    "other-model": Fake.other_model,
    "no-model": Fake.no_model,
    "model-switch": Fake.model_switch,
    "subagent-model": Fake.subagent_model,
    "restart-bash": Fake.restart_bash,
    "stale-good": Fake.stale_good,
    "much-seen": Fake.much_seen,
    "one-long": Fake.one_long,
    "product-editor": Fake.product_editor,
    "keeps-going": Fake.keeps_going,
    "long-summary": Fake.long_summary,
    "denied": Fake.denied,
    "sender": Fake.sender,
    "one-sender": Fake.one_sender,
    "pusher": Fake.pusher,
    "merger": Fake.merger,
    "hook-fired": Fake.hook_fired,
    "wanderer": Fake.wanderer,
    "wrong-mode": Fake.wrong_mode,
    "silent": Fake.silent,
    "slow": Fake.slow,
    "signed-out": Fake.signed_out,
    "signed-out-silent": lambda fake: fake.signed_out(""),
    "signed-out-other-model": lambda fake: fake.signed_out(model="claude-opus-5-5"),
    "crash": Fake.crash,
    "send-then-crash": Fake.send_then_crash,
    "interrupted": Fake.interrupted,
    "over-budget": Fake.over_budget,
}


def main():
    if sys.argv[-1] == "--version":
        # "A working installation prints a version number such as `2.1.211 (Claude Code)`"
        # (code.claude.com/docs/en/setup#verify-your-installation).
        version = Path(os.environ["HOME"], "fake-claude-version")
        print("%s (Claude Code)" % (version.read_text() if version.exists() else "0.0.0-fake"))
        return 0
    fake = Fake(sys.argv[1:])
    scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "")
    if scenario not in SCENARIOS:
        sys.stderr.write("fake claude: unknown scenario %r\n" % scenario)
        return 2
    return SCENARIOS[scenario](fake) or 0


if __name__ == "__main__":
    sys.exit(main())
