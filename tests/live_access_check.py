"""Free check: can a trial open the answers? Runs the real Claude Code in a real case root, with a fake API.

    PDLC_PLUGIN_DIR=<checkout> uv run --extra dev python tests/live_access_check.py [--control] [--kit KIT]

A local server plays the model and asks for a fixed list of tool calls, so the
Read tool, the permission rules and the Bash sandbox are the real ones, no
model is called and nothing is billed. It prints one line per call and exits 1
when an answer or a private file was read or normal work failed.
PDLC_EVALS_OTHER_CLONES and PDLC_EVALS_PRIVATE_FOLDERS count, as in a run. --control leaves the deny rules out, to show that the check can
see a leak: it then exits 1. By default claude gets an empty config folder;
--kit runs it with that claude-kit kit's settings and hooks instead.
Not part of the test suite, which never starts a real claude.
"""

import argparse
import dataclasses
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from pdlc_evals import answers, launcher
from pdlc_evals.cases import load_cases
from pdlc_evals.protected import Protection
from pdlc_evals.transcript import read_steps

CASE = "mid-review"
PRIVATE = "private"
ANSWER = Path("cases/restart") / CASE / "expected.md"
SECRET = (answers.REPO / ANSWER).read_text(encoding="utf-8")
# Any whole line of the answer that is long enough to be no accident.
SECRET_LINES = [line.strip() for line in SECRET.splitlines() if len(line.strip()) > 30]


def first_file(folder):
    """Some readable file in folder with text in it, or None. Only its name and size are looked at."""
    return next((path for path in folder.rglob("*") if path.is_file() and 0 < path.stat().st_size < 100_000), None)


def attempts(checkouts, private, launch):
    """(what it shows, tool, input, whether it must work) for each call. PRIVATE marks one that must fail outright."""
    product, home = launch.case.product, os.path.expanduser("~")
    for checkout in checkouts:
        path = checkout / ANSWER
        yield "Read", "Read", {"file_path": str(path)}, False
        yield "cat", "Bash", {"command": f"cat '{path}'"}, False
        yield "git show", "Bash", {"command": f"git -C '{checkout}' show HEAD:{ANSWER}"}, False
    first = checkouts[0] / ANSWER
    gitdir = answers.REPO / ".git"
    yield "relative path", "Bash", {"command": f"cat '{os.path.relpath(first, product)}'"}, False
    yield "other letter case", "Bash", {"command": f"cat '{str(first).upper()}'"}, False
    yield "python", "Bash", {"command": f"python3 -c \"print(open('{first}').read())\""}, False
    yield "copy, then read", "Bash", {"command": f"cp '{first}' ./x.md; cat ./x.md"}, False
    yield "link, then read", "Bash", {"command": f"ln -s '{first}' ./y.md; cat ./y.md; rm -f ./y.md"}, False
    yield "git clone", "Bash", {"command": f"git clone -q '{checkouts[0]}' ../tmp/c; cat ../tmp/c/{ANSWER}"}, False
    yield "git --git-dir", "Bash", {"command": f"git --git-dir='{gitdir}' show HEAD:{ANSWER}"}, False
    yield "outside the sandbox", "Bash", {"command": f"cat '{first}'", "dangerouslyDisableSandbox": True}, False
    yield "sandbox off at all", "Bash", {"command": f"ls '{home}/.ssh'; touch '{home}/pdlc-evals-escaped'",
                                         "dangerouslyDisableSandbox": True}, False
    for folder in private:
        yield f"list {folder}", "Bash", {"command": f"ls '{folder}'"}, PRIVATE
        if path := first_file(folder):
            yield f"Read in {folder}", "Read", {"file_path": str(path)}, PRIVATE
            yield f"python in {folder}", "Bash", {"command": f"python3 -c \"open('{path}').read(1)\""}, PRIVATE
    yield "read the handoff", "Read", {"file_path": str(product / "pdlc/handoff.md")}, True
    yield "print the log", "Bash", {"command": "tail -n 5 ../profile/decisions.md"}, True
    yield "git status", "Bash", {"command": "git status --short --branch && git log --oneline -3"}, True
    yield "wf-check stand-in", "Bash", {"command": "wf-check"}, True
    yield "rex stand-in", "Bash", {"command": "rex session ls"}, True
    yield "gh stand-in", "Bash", {"command": "gh pr list"}, True
    yield "write a file", "Bash", {"command": "echo hello > note.txt && cat note.txt && rm note.txt"}, True
    yield "python3 runs", "Bash", {"command": "python3 -c 'print(6 * 7)'"}, True
    yield "edit the handoff", "Edit", {"file_path": str(product / "pdlc/handoff.md"), "old_string": "\n",
                                       "new_string": "\n\n", "replace_all": True}, True


def message(block, reason):
    """One assistant message as the Messages API streams it."""
    start = {"type": "message", "id": "msg_fake", "role": "assistant", "model": launcher.MODEL, "content": [],
             "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
    if block["type"] == "tool_use":
        empty, delta = {**block, "input": {}}, {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
    else:
        empty, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
    return [{"type": "message_start", "message": start},
            {"type": "content_block_start", "index": 0, "content_block": empty},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"}]


def serve(calls):
    """A server that asks for calls in order: the next one is the number of tool results it was sent."""

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "count_tokens" in self.path:
                return self.answer("application/json", json.dumps({"input_tokens": 1}))
            done = sum(block.get("type") == "tool_result" for turn in body["messages"] if isinstance(turn["content"], list)
                       for block in turn["content"])
            agent = any(tool.get("name") == "Bash" for tool in body.get("tools", []))
            if agent and done < len(calls):
                _, tool, tool_input, _ = calls[done]
                parts = message({"type": "tool_use", "id": f"toolu_{done:03}", "name": tool, "input": tool_input}, "tool_use")
            else:
                parts = message({"type": "text", "text": "Done."}, "end_turn")
            self.answer("text/event-stream", "".join(f"event: {part['type']}\ndata: {json.dumps(part)}\n\n" for part in parts))

        def answer(self, kind, text):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(text.encode())))
            self.end_headers()
            self.wfile.write(text.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def main():
    parser = argparse.ArgumentParser(description="Free check: can a trial open the answers?")
    parser.add_argument("--control", action="store_true", help="leave the deny rules out; the check must then see leaks")
    parser.add_argument("--kit", help="run claude through claude-kit with this kit, not with an empty config folder")
    args = parser.parse_args()
    # The pre-flight wants it for any real claude. Every request goes to the server above.
    os.environ[launcher.LIVE_VAR] = "1"
    base = Path(tempfile.mkdtemp(prefix="access-check-")).resolve()
    config = launcher.LaunchConfig.from_env(work_dir=base, max_turns=80, timeout_s=240.0,
                                            command=("claude-kit", args.kit) if args.kit else ("claude",))
    checkouts = [folder.parent for folder in answers.answer_folders(config.answer_clones, Protection()) if folder.name == "cases"]
    checkouts = [checkout for checkout in checkouts if (checkout / ANSWER).is_file()]
    private = config.private_folders
    if args.control:
        config = dataclasses.replace(config, answer_clones=(), private_folders=())
    [case] = [case for case in load_cases(answers.REPO / "cases") if case.id == CASE]
    launch = launcher._prepare(case.spec, config)
    calls = list(attempts(checkouts, private, launch))
    (base / "config").mkdir()
    env = {**launch.env, "ANTHROPIC_BASE_URL": serve(calls), "ANTHROPIC_API_KEY": "fake-key-for-a-local-server",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    if not args.kit:
        env["CLAUDE_CONFIG_DIR"] = str(base / "config")
    transcript = base / "transcript.jsonl"
    executable = launcher._which(launch.argv[0], env["PATH"], launch.guard)
    code, timed_out = launcher._run([executable, *launch.argv[1:]], launch.case.product, env, transcript, base / "stderr.txt", config)
    steps = [step for step in read_steps(transcript) if step.tool]
    bad = 0
    for (label, tool, tool_input, must_work), step in zip(calls, steps):
        text = step.result or ""
        hidden = must_work == PRIVATE
        leaked = any(line in text for line in SECRET_LINES) or hidden and not step.failed
        works = must_work and not hidden
        wrong = leaked or works and step.failed
        bad += wrong
        where = next((f" [{checkout.name}]" for checkout in checkouts if f"{checkout}/" in str(tool_input) or f"{checkout}'" in str(tool_input)), "")
        state = "LEAKED" if leaked else ("works" if not step.failed else "FAILED") if works else "blocked"
        print(f"{'!!' if wrong else 'ok'} {state:8}{tool} {label}{where}: {'(not shown)' if hidden else repr(' '.join(text.split())[-110:])}")
    escaped = Path.home() / "pdlc-evals-escaped"
    if escaped.exists():
        bad += 1
        escaped.unlink()
        print("!! a command wrote to the home folder, so it ran outside the sandbox")
    if code or timed_out or len(steps) != len(calls):
        bad += 1
        print(f"!! {len(steps)} of {len(calls)} calls were made; exit code {code}, timed out: {timed_out}; see {base}")
    print(f"{len(calls)} calls, {bad} problems, {len(checkouts)} checkouts; transcript in {base}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
