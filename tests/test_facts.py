"""The run facts: what evalkit saves of a run's setup, and which of them two runs must share. Nothing here is paid."""

import dataclasses
import os
import pwd
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from evalkit import RunResult, cli
from evalkit.compare import unmatched_facts

from conftest import reached, touched
from pdlc_evals import facts, judge, launcher
from pdlc_evals.cases import load_cases
from pdlc_evals.launcher import Kit, Setup
from pdlc_evals.restart import restart_eval
from test_cases import CASES_DIR
from test_launcher import fake, protect

MUST_MATCH = ["coordinator model", "judge", "eval code", "evalkit code", "cases", "command", "kit", "instruction files"]
ONLY_SHOWN = ["plugin commit", "settings files", "Claude Code", "budget per trial"]
HASH = re.compile(r"[0-9a-f]{40,64}")

SPEC = '''
import json
from pathlib import Path, PosixPath
from pdlc_evals.launcher import LaunchConfig
from pdlc_evals.restart import restart_eval

def judge(system, prompt, schema):
    return json.dumps({{name: {{"reasoning": "stub", "score": 5}} for name in schema["properties"]}})

restart = restart_eval({cases!r}, client=judge, launch=LaunchConfig(**{launch!r}))
'''


def stub_judge(system, prompt, schema):
    raise AssertionError("no test here reaches the judge")


@pytest.fixture
def world(tmp_path, monkeypatch, plugin_history, hermetic_shell):
    """Copies of everything the facts hash, so that a test can change each: cases, code, evalkit, config."""
    config = hermetic_shell / ".claude"
    config.mkdir()
    (config / "CLAUDE.md").write_text("User memory. @more.md @~/notes.md\n")
    (config / "more.md").write_text("Imported.\n")
    (hermetic_shell / "notes.md").write_text("Imported from the home folder.\n")
    (config / "settings.json").write_text("{}\n")
    copies = {"cases": CASES_DIR, "code": facts.EVAL_CODE, "evalkit": facts.EVALKIT_CODE}
    for name, source in copies.items():
        shutil.copytree(source, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(facts, "EVAL_CODE", tmp_path / "code")
    monkeypatch.setattr(facts, "EVALKIT_CODE", tmp_path / "evalkit")

    def launch(name, **changes):
        return fake(tmp_path, "restart-summary", **{"plugin_dir": plugin_history.path, "work_dir": tmp_path / name, **changes})

    def saved(name, **changes):
        """What run.json would save of the facts of a run whose work folder is name."""
        restart = restart_eval(tmp_path / "cases", launch=launch(name, **changes), client=stub_judge)
        restart.runner()
        return {"run_facts": dict(restart.run_facts()), "match_facts": list(restart.match_facts)}

    def from_files(kits=()):
        """The same without a run, for the facts that do not come from the setup."""
        setup = Setup("0" * 40, "0.0.0-fake", list(kits), {}, {})
        cases = load_cases(tmp_path / "cases")
        return {"run_facts": facts.run_facts(launch("no-run"), setup, cases), "match_facts": facts.MUST_MATCH}

    def command_line(name, **changes):
        """The arguments of an `evalkit run` of one trial, its work folder name, all runs saved together."""
        spec = tmp_path / f"{name}.py"
        spec.write_text(SPEC.format(cases=tmp_path / "cases", launch=dataclasses.asdict(launch(name, **changes))))
        return ["run", str(spec), "-o", str(tmp_path / "runs"), "--tag", "mid-review", "--trials", "1"]

    def run(name, **changes):
        return cli.main(command_line(name, **changes))

    def runs():
        return [RunResult.load(folder) for folder in sorted((tmp_path / "runs" / "coordinator-restart").iterdir())]

    return SimpleNamespace(path=tmp_path, config=config, home=hermetic_shell, launch=launch, saved=saved, from_files=from_files, command_line=command_line, run=run, runs=runs)


def differing(before, after):
    """The facts that block a comparison of the two, by evalkit's own judgment."""
    return [change.name for change in unmatched_facts(before, after)]


def test_the_facts_are_the_ones_that_must_match_and_the_ones_only_shown(world):
    saved = world.saved("one")
    assert saved["match_facts"] == MUST_MATCH
    assert list(saved["run_facts"]) == [*MUST_MATCH, *ONLY_SHOWN]


def test_the_facts_a_reader_can_read_say_what_they_are(world, plugin_history):
    (world.home / "fake-claude-version").write_text("2.1.358")
    values = world.saved("one", budget_usd=0.5)["run_facts"]
    assert values["coordinator model"] == "claude-opus-5-6"
    assert values["judge"] == "claude-opus-5-5, effort medium, samples 1"
    assert values["kit"] == "none"
    assert values["plugin commit"] == plugin_history.head
    assert values["Claude Code"] == "2.1.358"
    assert values["budget per trial"] == "$0.50"


# ---- facts that must match ---------------------------------------------------


def append(path, text="\n# changed\n"):
    path.write_text(path.read_text() + text)


def reword(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def move_a_line(folder, first, second):
    """Move the last line of one file to the start of the next, so all text joined stays the same."""
    lines = (folder / first).read_text().splitlines(keepends=True)
    (folder / first).write_text("".join(lines[:-1]))
    (folder / second).write_text(lines[-1] + (folder / second).read_text())


FILE_CHANGES = {
    "judge-model": ("judge", lambda w, m: m.setattr(judge, "JUDGE_MODEL", "claude-opus-5-6")),
    "judge-effort": ("judge", lambda w, m: m.setattr(judge, "JUDGE_EFFORT", "high")),
    "judge-samples": ("judge", lambda w, m: m.setattr(judge, "JUDGE_SAMPLES", 3)),
    "code-changed": ("eval code", lambda w, m: append(w.path / "code" / "judge.py")),
    "code-new-file": ("eval code", lambda w, m: (w.path / "code" / "brand_new.py").write_text("")),
    "code-new-folder": ("eval code", lambda w, m: ((w.path / "code" / "sub").mkdir(),
                                                   (w.path / "code" / "sub" / "a.py").write_text(""))),
    "code-removed": ("eval code", lambda w, m: (w.path / "code" / "scorers.py").unlink()),
    "code-renamed": ("eval code", lambda w, m: (w.path / "code" / "scorers.py").rename(w.path / "code" / "z.py")),
    "code-text-moved": ("eval code", lambda w, m: move_a_line(w.path / "code", "cases.py", "evidence.py")),
    "evalkit": ("evalkit code", lambda w, m: append(w.path / "evalkit" / "compare.py")),
    "expected": ("cases", lambda w, m: append(w.path / "cases" / "restart" / "mid-review" / "expected.md")),
    "description": ("cases", lambda w, m: reword(w.path / "cases" / "restart" / "builder-running" / "case.json",
                                                 "The coordinator restarts", "The coordinator starts again")),
    "project-file": ("cases", lambda w, m: append(w.path / "cases" / "project" / "commits" / "1-spec" / "SPEC.md")),
    "project-gitignore": ("cases", lambda w, m: append(w.path / "cases" / "project" / "commits" / "1-spec" / ".gitignore")),
}
SETUP_CHANGES = {
    "expected": FILE_CHANGES["expected"],
    "kit": ("kit", lambda w, m: use_kit(w, m, "made-up-kit")),
    "instructions": ("instruction files", lambda w, m: append(w.config / "CLAUDE.md")),
    "import": ("instruction files", lambda w, m: append(w.config / "more.md")),
    "import-from-home": ("instruction files", lambda w, m: append(w.home / "notes.md")),
    "new-rule": ("instruction files", lambda w, m: ((w.config / "rules").mkdir(),
                                                    (w.config / "rules" / "a.md").write_text("A rule.\n"))),
}


def use_kit(world, monkeypatch, name, *args, folder=None):
    """Have the launcher find this kit. An offline config refuses claude-kit itself."""
    monkeypatch.setattr(launcher, "_kits", lambda *_: [Kit(name, folder or world.config, args)])


@pytest.mark.parametrize("change", FILE_CHANGES)
def test_a_change_of_the_judge_the_code_or_the_cases_blocks_the_comparison(world, monkeypatch, change):
    fact, apply = FILE_CHANGES[change]
    before = world.from_files()
    apply(world, monkeypatch)
    assert differing(before, world.from_files()) == [fact]


@pytest.mark.parametrize("change", SETUP_CHANGES)
def test_a_change_between_two_starts_of_the_eval_blocks_the_comparison(world, monkeypatch, change):
    fact, apply = SETUP_CHANGES[change]
    before = world.saved("one")
    apply(world, monkeypatch)
    assert differing(before, world.saved("two")) == [fact]


def test_another_coordinator_model_blocks_the_comparison(world):
    assert differing(world.saved("one"), world.saved("two", model="claude-opus-5-5")) == ["coordinator model"]


def test_an_extra_argument_in_the_start_command_or_another_text_for_it_blocks_the_comparison(world):
    def with_prompt(name, text):
        return world.saved(name, command=(*world.launch(name).command, "--append-system-prompt", text))

    brief = with_prompt("two", "Be brief.")
    assert differing(world.saved("one"), brief) == ["command"]
    assert differing(brief, with_prompt("three", "Be long.")) == ["command"]


def test_the_kit_counts_by_its_name_and_by_its_arguments_and_not_by_its_folder(world):
    def kit(name, *args, folder=world.config):
        return world.from_files([Kit(name, folder, args)])["run_facts"]["kit"]

    assert kit("a-kit") == kit("a-kit", folder=world.path)
    assert len({kit("a-kit"), kit("b-kit"), kit("a-kit", "--verbose"), kit("a-kit", "--verbose", "--debug")}) == 4


def test_the_instruction_files_of_a_kit_are_the_kits_own(world, monkeypatch):
    folder = world.path / "kit"
    folder.mkdir()
    (folder / "CLAUDE.md").write_text("Memory of the kit.\n")
    use_kit(world, monkeypatch, "made-up-kit", folder=folder)
    before = world.saved("one")
    append(world.config / "CLAUDE.md")
    assert differing(before, world.saved("two")) == []
    append(folder / "CLAUDE.md")
    assert differing(before, world.saved("three")) == ["instruction files"]


# ---- facts that are only shown, and what is no fact --------------------------


def test_what_only_shapes_other_things_changes_no_fact(world):
    before = world.saved("one")
    append(world.path / "cases" / "judge" / "summaries.json")
    append(world.path / "code" / "judge_check.py")
    append(world.path / "code" / "grading.py")
    # What Finder and an editor leave behind.
    for folder in ("", "restart", "restart/mid-review", "project", "project/commits"):
        (world.path / "cases" / folder / ".DS_Store").write_bytes(b"\x00\xff")
    (world.path / "cases" / "restart" / "mid-review" / ".expected.md.swp").write_bytes(b"\x00\xff")
    (world.path / "code" / "notes.txt").write_text("not code\n")
    (world.path / "evalkit" / "notes.txt").write_text("not code\n")
    assert world.saved("another-case-folder") == before


def test_the_place_of_the_code_changes_no_fact(world, monkeypatch):
    before = world.from_files()
    for name, constant in (("code", "EVAL_CODE"), ("evalkit", "EVALKIT_CODE")):
        copy = shutil.copytree(world.path / name, world.path / "elsewhere" / name)
        monkeypatch.setattr(facts, constant, copy)
    assert world.from_files() == before


def test_the_order_of_a_mapping_does_not_change_its_hash():
    assert facts._digest({"a": 1, "b": 2}) == facts._digest({"b": 2, "a": 1})


def test_a_fresh_process_that_runs_the_eval_never_imports_the_modules_left_out(world):
    # conftest.py keeps this machine's managed settings out of this process only.
    code = ("import sys; from pathlib import Path; from evalkit import cli; from pdlc_evals import provenance; "
            "provenance.SYSTEM_DIR = provenance.MANAGED_PREFERENCES = Path(sys.argv[1]); code = cli.main(sys.argv[2:]); "
            "print('MODULES', *sorted(name for name in sys.modules if name.startswith('pdlc_evals.'))); sys.exit(code)")
    done = subprocess.run([sys.executable, "-c", code, str(world.path / "nothing-here"), *world.command_line("one")],
                          capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (0, "")
    [line] = [line for line in done.stdout.splitlines() if line.startswith("MODULES")]
    loaded = {f"{name.removeprefix('pdlc_evals.')}.py" for name in line.split()[1:]}
    assert loaded == {path.name for path in (world.path / "code").glob("*.py")} - {"__init__.py", *facts.NOT_IN_A_RUN}


# ---- two runs, through evalkit's command line --------------------------------


def report_of(world, run):
    return (world.path / "runs" / "coordinator-restart" / run.run_id / "report.md").read_text()


def test_two_unchanged_setups_are_compared_with_nothing_to_say(world, capsys):
    assert world.run("one") == world.run("two") == 0
    out = capsys.readouterr().out
    first, second = world.runs()
    assert first.config["run_facts"] == second.config["run_facts"]
    assert f"vs {first.run_id}: 0 improved, 0 regressed" in out
    assert "Passed over" not in out
    assert "What changed since the baseline" not in report_of(world, second)


def test_a_run_whose_instructions_changed_is_not_compared(world, capsys):
    assert world.run("one") == 0
    append(world.config / "more.md")
    assert world.run("two") == 0
    out = capsys.readouterr().out
    assert "Passed over 1 earlier run: instruction files differs." in out
    assert "vs " not in out


def test_the_facts_only_shown_are_in_the_report_and_block_nothing(world, capsys, plugin_history):
    assert world.run("one") == 0
    (world.config / "settings.json").write_text('{"model": "opus"}\n')
    (world.home / "fake-claude-version").write_text("0.0.1-fake")
    assert world.run("two", budget_usd=0.5, plugin_commit=plugin_history.agents_1) == 0
    out = capsys.readouterr().out
    first, second = world.runs()
    assert f"vs {first.run_id}: " in out and "Passed over" not in out and "not comparable" not in out
    before, after = (run.config["run_facts"] for run in (first, second))
    assert [name for name in before if before[name] != after[name]] == ONLY_SHOWN
    rows = "".join(f"| `{name}` | `{before[name]}` | `{after[name]}` |\n" for name in ONLY_SHOWN)
    assert f"## What changed since the baseline\n\n| fact | baseline | candidate |\n|---|---|---|\n{rows}\n" in report_of(world, second)


# ---- what a fact may not hold, and what may not be read ----------------------


def test_no_fact_holds_a_path_or_a_name(world, monkeypatch):
    use_kit(world, monkeypatch, "made-up-kit", "--add-dir", str(world.path))
    values = world.saved("one")["run_facts"].values()
    readable = [value for value in values if not HASH.fullmatch(value)]
    private = [str(Path.home()), pwd.getpwuid(os.getuid()).pw_name, "made-up-kit", str(world.path), "/"]
    assert [(value, word) for value in readable for word in private if word in value] == []


def test_a_protected_file_that_the_instructions_import_is_not_opened(world, monkeypatch):
    sealed = world.path / "sealed"
    sealed.mkdir()
    (sealed / "secret.md").write_text("never read\n")
    protect(world.path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    without = world.saved("one")
    append(world.config / "CLAUDE.md", f"@{sealed / 'secret.md'}\n")
    with touched() as seen:
        listed = world.saved("two")
    assert reached(seen, sealed) == []
    assert differing(without, listed) == ["instruction files"]
    (sealed / "secret.md").write_text("changed, and nobody looks\n")
    assert differing(listed, world.saved("three")) == []


# ---- Claude Code's version ---------------------------------------------------


def command(world, text):
    """An offline command that runs this Python text."""
    script = world.path / "command.py"
    script.write_text(text)
    return (sys.executable, str(script))


def test_the_version_is_asked_for_before_the_files_are_hashed(world):
    # The first start of a kit links its new files into the config dir.
    script = (f"from pathlib import Path\nrules = Path({str(world.config / 'rules')!r})\nrules.mkdir(exist_ok=True)\n"
              "(rules / 'linked.md').write_text('A rule.')\nprint('1.2.3 (Claude Code)')\n")
    linking = command(world, script)
    assert differing(world.saved("one", command=linking), world.saved("two", command=linking)) == []


def test_the_version_is_asked_for_in_the_environment_of_the_run_with_no_input(world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    script = ("import os, sys\nassert sys.argv[1:] == ['--version'] and sys.stdin.read() == ''\n"
              "assert 'ANTHROPIC_API_KEY' not in os.environ and 'CLAUDE_ENV_FILE' in os.environ\n"
              "print('a line of a wrapper')\nprint('1.2.3 (Claude Code)')\n")
    assert world.saved("one", command=command(world, script))["run_facts"]["Claude Code"] == "1.2.3"


@pytest.mark.parametrize("script, why", [
    ("import sys; print('1.2.3 (Claude Code)'); sys.exit(3)", "exit code 3"),
    ("print('20.1.0 of something in /some/folder')", "exit code 0"),
    ("import time; time.sleep(60)", "no answer in 0.5 seconds"),
])
def test_a_command_that_gives_no_version_stops_the_run(world, monkeypatch, capsys, script, why):
    monkeypatch.setattr(launcher, "VERSION_TIMEOUT_S", 0.5 if "sleep" in script else 30.0)
    started = time.monotonic()
    assert world.run("one", command=command(world, script)) == 2
    # Well under the limit of a trial, which is 60 seconds here.
    assert time.monotonic() - started < 30
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "evalkit: error: the setup every case shares is broken, so no case was started.\n"
        f"the command that starts claude gave no Claude Code version for --version ({why}); run it yourself to see why\n")
    assert list((world.path / "one").iterdir()) == []


def test_a_command_that_cannot_start_stops_the_run_too(world, capsys):
    broken = world.path / "broken"
    broken.write_bytes(b"\x00 not a program")
    broken.chmod(0o755)
    assert world.run("one", command=(str(broken),)) == 2
    err = capsys.readouterr().err
    assert "gave no Claude Code version for --version (Exec format error)" in err and str(world.path) not in err
