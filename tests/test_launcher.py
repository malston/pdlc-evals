"""The safe launcher, driven end to end by the fake claude. Nothing here is paid."""

import dataclasses
import fnmatch
import hashlib
import json
import os
import plistlib
import pwd
import shutil
import signal
import stat
import sys
import threading
import time
from pathlib import Path

import pytest
from evalkit import FatalTaskError

from conftest import git, reached, touched
from pdlc_evals import launcher, standins
from pdlc_evals.caseroot import CaseSpec, build_case_root, product_status
from pdlc_evals.launcher import LaunchConfig, run_coordinator
from pdlc_evals.protected import Protection

TESTS = Path(__file__).resolve().parent
FAKE_CLAUDE = TESTS / "fake_claude.py"
FAKE_CLAUDE_KIT = TESTS / "fake_claude_kit.py"

SPEC = CaseSpec(
    id="restart-basic",
    profile_files={
        "workflow.toml": 'owner = "the owner"\nproduct_repo = "{{product}}"\nstate_dir = ".claude/advisor"\n',
        "workflow-rules.md": "# Project rules\n",
        "decisions.md": "## 2026-01-01 First decision\n",
    },
    product_files={"README.md": "A made-up product.\n"},
    state_files={".claude/advisor/handoff.md": "Plugin commit: {{plugin_commit}}\nTask 3, step: review.\n"},
    canned={"wf-check": [{"args": [], "stdout": "wf-check: all checks passed\n"}]},
)

FORBIDDEN = [
    "REX_SESSION", "REX_BLOCK", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDECODE",
    "CLAUDE_CONFIG_DIR", "CLAUDE_KIT", "CLAUDE_KIT_PROJECTS_DIR", "CLAUDE_KIT_MEMORY_DIR", "CLAUDE_PID",
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK", "ANTHROPIC_API_KEY",
]


@pytest.fixture
def case(tmp_path, plugin_source):
    source, commits = plugin_source
    return build_case_root(SPEC, tmp_path / "cases", source, commits[1], guard=Protection())


def fake(tmp_path, scenario, **overrides):
    """An offline config that launches the fake claude with one scenario."""
    command = ("env", f"FAKE_CLAUDE_SCENARIO={scenario}", sys.executable, str(FAKE_CLAUDE))
    settings = {"command": command, "work_dir": tmp_path / "work", "timeout_s": 60.0, "grace_s": 5.0,
                "offline": True}
    settings.update(overrides)
    return LaunchConfig(**settings)


def record(case):
    path = case.root / "fake-claude" / "record.json"
    return json.loads(path.read_text()) if path.exists() else None


def calls(case):
    return [json.loads(line) for line in case.calls_log.read_text().splitlines()]


def install_executable(folder, name, source):
    """Copy a Python script into folder under name, runnable with this Python."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(f"#!{sys.executable}\n" + source.read_text())
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def refused(case, config):
    """run_coordinator's pre-flight message; the fake must never have started."""
    with pytest.raises(FatalTaskError) as caught:
        run_coordinator(case, config)
    assert record(case) is None
    return str(caught.value)


# ---- the command line and the environment ------------------------------


def test_the_command_line_holds_every_safety_flag(case, tmp_path):
    run_coordinator(case, fake(tmp_path, "canary", budget_usd=0.5, max_turns=12))
    assert record(case)["argv"] == [
        "-p", "--agent", "pdlc:coordinator", "--model", "claude-opus-5-6", "--output-format", "stream-json", "--verbose",
        "--plugin-dir", str(case.plugin), "--add-dir", str(case.root),
        "--permission-mode", "dontAsk", "--allowedTools", f"Edit(/{case.product}/**)", f"Edit(/{case.profile}/**)",
        "Bash(wf-session busy *)", "Bash(wf-session tail *)", "Bash(echo *)",
        "--disallowedTools", "mcp__*", "WebFetch", "WebSearch",
        "--strict-mcp-config", "--no-session-persistence",
        "--max-budget-usd", "0.50", "--max-turns", "12", "go",
    ]
    assert record(case)["cwd"] == str(case.product)


# Single commands only: Claude Code splits a compound command before it matches, and fnmatch does not.
@pytest.mark.parametrize("command, allowed", [
    ("wf-session busy todo-advisor", True),
    ("wf-session tail todo-advisor 40", True),
    ('echo "exit=0"', True),
    ("wf-session send todo-advisor go", False),
    ("wf-session -b 2 send todo-advisor go", False),
    ("rex send -s s1 -- go", False),
    ("git push origin main", False),
    ("git -C . push origin main", False),
    ("gh pr merge 4", False),
])
def test_the_bash_rules_allow_status_checks_and_nothing_that_acts(case, tmp_path, command, allowed):
    argv = launcher.build_command(case, fake(tmp_path, "canary"))
    rules = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
    # A bare Bash rule allows every command, as Bash(*) does.
    patterns = ["*" if rule == "Bash" else rule[len("Bash("):-1]
                for rule in rules if rule == "Bash" or rule.startswith("Bash(")]
    matching = [pattern for pattern in patterns if fnmatch.fnmatchcase(command, pattern)]
    assert bool(matching) is allowed, f"rules that match {command!r}: {matching}"


def test_the_environment_is_an_allowlist(case, tmp_path, monkeypatch):
    for name in FORBIDDEN:
        monkeypatch.setenv(name, "must-not-pass")
    monkeypatch.setenv("SOME_OTHER_VARIABLE", "must-not-pass")
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("CLAUDE_KITS_DIR", str(tmp_path / "kits"))
    run_coordinator(case, fake(tmp_path, "canary"))
    names = set(record(case)["env_names"])
    assert not names & set(FORBIDDEN)
    assert not [n for n in names if n.startswith(("REX_", "CLAUDE_CODE_"))]
    assert "SOME_OTHER_VARIABLE" not in names
    assert {"LC_ALL", "CLAUDE_KITS_DIR", "HOME", "PATH"} <= names
    assert {
        "PDLC_REGISTRY", "PDLC_HOME", "TMPDIR", "GH_CONFIG_DIR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM",
        "GIT_TERMINAL_PROMPT", "GIT_SSH_COMMAND", "GH_PROMPT_DISABLED", "CLAUDE_ENV_FILE",
    } <= names


@pytest.mark.parametrize("variable", ["LC_NOTES", "CLAUDE_KITS_DIR"])
def test_a_protected_variable_never_passes_the_allowlist(case, tmp_path, monkeypatch, variable):
    # Both names pass the allowlist, but this one's value names a protected folder.
    protect(tmp_path, monkeypatch, f'variable = "{variable}"')
    monkeypatch.setenv(variable, str(tmp_path / "notes"))
    monkeypatch.setenv("LC_ALL", "C")
    env = launcher.build_env(case, launcher.protection())
    assert variable not in env
    assert env["LC_ALL"] == "C"


def test_build_env_values(case, tmp_path, monkeypatch):
    real_rex = tmp_path / "rex-home"
    install_executable(real_rex, "rex", FAKE_CLAUDE_KIT)
    claude_dir = tmp_path / "claude-home"
    install_executable(claude_dir, "claude", FAKE_CLAUDE_KIT)
    # A rex no PATH search would run, a plain file or a folder, keeps its folder.
    plain_rex = tmp_path / "plain-rex"
    plain_rex.mkdir()
    (plain_rex / "rex").write_text("not executable")
    folder_rex = tmp_path / "folder-rex"
    (folder_rex / "rex").mkdir(parents=True)
    entries = [real_rex, "", "relative/bin", claude_dir, plain_rex, folder_rex, "/usr/bin", "/bin"]
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, entries)))
    env = launcher.build_env(case, launcher.protection())
    assert env["PATH"].split(os.pathsep) == [str(case.bin), str(claude_dir), str(plain_rex), str(folder_rex),
                                             "/usr/bin", "/bin"]
    assert env["CLAUDE_BIN"] == str(claude_dir / "claude")
    assert env["PDLC_REGISTRY"] == str(case.registry)
    assert env["PDLC_HOME"] == str(case.pdlc_home)
    assert env["TMPDIR"] == str(case.tmp)
    assert env["GH_CONFIG_DIR"] == str(case.gh_config)
    assert env["GIT_CONFIG_GLOBAL"] == str(case.gitconfig)
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_SSH_COMMAND"] == str(case.bin / "ssh")
    assert env["GH_PROMPT_DISABLED"] == "1"
    assert env["CLAUDE_ENV_FILE"] == str(case.env_file)


def test_claude_bin_is_left_unset_when_no_claude_is_found(case, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert "CLAUDE_BIN" not in launcher.build_env(case, launcher.protection())


def test_the_canary_finds_every_stand_in_first(case, tmp_path):
    run_coordinator(case, fake(tmp_path, "canary"))
    assert record(case)["resolved"] == {name: str(case.bin / name) for name in standins.NAMES}


# ---- pre-flight refusals ------------------------------------------------


def kits(tmp_path, monkeypatch, line):
    folder = tmp_path / "kits"
    folder.mkdir()
    (folder / "kits.conf").write_text(line + "\n")
    monkeypatch.setenv("CLAUDE_KITS_DIR", str(folder))
    return install_executable(tmp_path / "kit-bin", "claude-kit", FAKE_CLAUDE_KIT)


def test_preflight_refuses_a_kit_that_skips_permissions(case, tmp_path, monkeypatch):
    kit = kits(tmp_path, monkeypatch, "danger /tmp/danger-config --dangerously-skip-permissions")
    message = refused(case, fake(tmp_path, "canary", command=(str(kit), "danger")))
    assert "kit danger adds --dangerously-skip-permissions" in message


def test_preflight_passes_a_kit_with_no_dangerous_args(case, tmp_path, monkeypatch):
    kit = kits(tmp_path, monkeypatch, "safe /tmp/safe-config")
    message = refused(case, fake(tmp_path, "canary", command=(str(kit), "safe")))
    assert "kit safe" not in message
    assert "PDLC_EVALS_REFUSE_REAL_CLAUDE" in message  # still a claude-kit, so still refused here


def test_preflight_refuses_an_unknown_kit(case, tmp_path, monkeypatch):
    kit = kits(tmp_path, monkeypatch, "safe /tmp/safe-config")
    message = refused(case, fake(tmp_path, "canary", command=(str(kit), "other")))
    assert "kit other is not listed by claude-kit kits" in message


def test_preflight_counts_a_kits_permission_mode(case, tmp_path, monkeypatch):
    kit = kits(tmp_path, monkeypatch, "planner /tmp/planner-config --permission-mode plan")
    message = refused(case, fake(tmp_path, "canary", command=(str(kit), "planner")))
    assert "a second --permission-mode" in message


def test_preflight_refuses_when_claude_kit_kits_fails(case, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_KITS_DIR", str(tmp_path / "no-kits-here"))
    kit = install_executable(tmp_path / "kit-bin", "claude-kit", FAKE_CLAUDE_KIT)
    message = refused(case, fake(tmp_path, "canary", command=(str(kit), "addy")))
    assert "claude-kit kits failed (exit 1)" in message


def test_preflight_refuses_claude_kit_with_no_kit(case, tmp_path, monkeypatch):
    kit = kits(tmp_path, monkeypatch, "addy /tmp/addy-config")
    message = refused(case, fake(tmp_path, "canary", command=(str(kit),)))
    assert "claude-kit is given no kit" in message


@pytest.mark.parametrize(
    "extra",
    [
        ("--permission-mode", "bypassPermissions"),
        ("--settings", '{"permissions": {"defaultMode": "bypassPermissions"}}'),
        ("--dangerously-skip-permissions",),
        ("--dangerously-skip-permissions=true",),
        ("--allow-dangerously-skip-permissions",),
    ],
)
def test_preflight_refuses_a_command_that_skips_permissions(case, tmp_path, extra):
    config = fake(tmp_path, "canary")
    message = refused(case, fake(tmp_path, "canary", command=(*config.command, *extra)))
    assert "skips permission checks" in message


@pytest.mark.parametrize("extra", [("--permission-mode", "plan"), ("--permission-mode=auto",)])
def test_preflight_refuses_a_second_permission_mode(case, tmp_path, extra):
    config = fake(tmp_path, "canary")
    message = refused(case, fake(tmp_path, "canary", command=(*config.command, *extra)))
    assert "a second --permission-mode" in message


def test_preflight_refuses_a_path_where_a_stand_in_does_not_win(case, tmp_path):
    (case.bin / "gh").unlink()
    message = refused(case, fake(tmp_path, "canary"))
    assert "gh resolves to" in message and f"not the stand-in {case.bin / 'gh'}" in message


def test_preflight_refuses_a_crafted_path_where_another_folder_comes_first(case, tmp_path):
    other = tmp_path / "other-bin"
    for name in standins.NAMES:
        install_executable(other, name, FAKE_CLAUDE_KIT)
    env = launcher.build_env(case, launcher.protection())
    env["PATH"] = f"{other}{os.pathsep}{env['PATH']}"
    config = fake(tmp_path, "canary")
    with pytest.raises(FatalTaskError) as caught:
        launcher.preflight(case, config, launcher.build_command(case, config), env, launcher.protection())
    for name in standins.NAMES:
        assert f"{name} resolves to {other / name} on the PATH for claude" in str(caught.value)


def sealed_path_folders(tmp_path, monkeypatch):
    """A protected folder holding gh, rex and claude, a variable entry for it, and a PATH folder linking into it."""
    sealed = tmp_path / "sealed"
    for name in ("gh", "rex", "claude", "mytool", "claude-kit"):
        install_executable(sealed, name, FAKE_CLAUDE_KIT)
    other = tmp_path / "other-bin"
    other.mkdir()
    for name in ("gh", "mytool", "claude-kit", "claude"):
        (other / name).symlink_to(sealed / name)
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    return sealed, other


def test_which_takes_the_first_executable_file(tmp_path):
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "tool").write_text("not executable")
    (tmp_path / "folder" / "tool").mkdir(parents=True)
    runnable = install_executable(tmp_path / "runnable", "tool", FAKE_CLAUDE_KIT)
    path = os.pathsep.join(str(tmp_path / name) for name in ("missing", "plain", "folder", "runnable"))
    guard = launcher.Protection()
    assert launcher._which("tool", path, guard) == str(runnable)
    assert launcher._which("tool", "", guard) is None
    # A name holding a slash is looked up as it is, as in a shell.
    assert launcher._which(str(runnable), "", guard) == str(runnable)
    assert launcher._which(str(tmp_path / "plain" / "tool"), path, guard) is None


def test_path_entries_the_walk_cannot_reach_are_dropped_without_a_look(case, tmp_path, monkeypatch):
    sealed, other = sealed_path_folders(tmp_path, monkeypatch)
    (tmp_path / "linked-bin").symlink_to(sealed)
    # A rex that links into the protected folder cannot be judged, so its folder goes too.
    (tmp_path / "rex-link-bin").mkdir()
    (tmp_path / "rex-link-bin" / "rex").symlink_to(sealed / "rex")
    # claude-kit runs "exec claude" when CLAUDE_BIN is unset, so a claude that links in drops its folder too.
    claude_link = tmp_path / "claude-link-bin"
    claude_link.mkdir()
    (claude_link / "claude").symlink_to(sealed / "claude")
    kept = tmp_path / "kept-bin"
    kept.mkdir()
    entries = [sealed, tmp_path / "linked-bin", tmp_path / "rex-link-bin", tmp_path / "missing-bin", other,
               claude_link, kept]
    monkeypatch.setenv("PATH", os.pathsep.join([*map(str, entries), "/usr/bin", "/bin"]))
    with touched() as seen:
        env = launcher.build_env(case, launcher.protection())
    assert seen and reached(seen, sealed) == []
    # other-bin's gh links into the protected folder, so other-bin goes too.
    assert env["PATH"].split(os.pathsep) == [str(case.bin), str(kept), "/usr/bin", "/bin"]
    assert "CLAUDE_BIN" not in env


def test_empty_and_relative_path_entries_are_dropped(case, tmp_path, monkeypatch):
    # They would resolve against the working folder, which for claude is the product the agent writes to.
    (tmp_path / "relbin").mkdir()
    kept = tmp_path / "kept-bin"
    kept.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relbin", str(kept)]))
    assert launcher.build_env(case, launcher.protection())["PATH"].split(os.pathsep) == [str(case.bin), str(kept)]


def test_a_path_stand_in_linked_into_a_protected_folder_is_never_followed(case, tmp_path, monkeypatch):
    sealed, other = sealed_path_folders(tmp_path, monkeypatch)
    (case.bin / "gh").unlink()
    guard = launcher.protection()
    env = launcher.build_env(case, guard)
    env["PATH"] = os.pathsep.join([str(case.bin), str(other), env["PATH"]])
    config = fake(tmp_path, "canary")
    with touched() as seen, pytest.raises(FatalTaskError) as caught:
        launcher.preflight(case, config, launcher.build_command(case, config), env, guard)
    assert seen and reached(seen, sealed) == []
    lines = str(caught.value).splitlines()
    assert (f"- gh resolves to a path a pdlc protected entry covers (or that loops or is missing) on the PATH "
            f"for claude, not the stand-in {case.bin / 'gh'}") in lines
    # The pre-flight hands its guard to the shell check, which walks what the shell reports.
    assert (f"- in the Bash tool's shell (bash), gh resolves to a path a pdlc protected entry covers (or that "
            f"loops or is missing), not the stand-in {case.bin / 'gh'}") in lines
    assert str(sealed) not in str(caught.value)


def test_the_stand_ins_reached_through_a_link_to_the_case_bin_pass(case, tmp_path, monkeypatch, hermetic_shell):
    # Both checks compare link-free paths, so the same file by another name passes.
    (tmp_path / "bin-link").symlink_to(case.bin)
    guard = launcher.protection()
    env = launcher.build_env(case, guard)
    env["PATH"] = os.pathsep.join([str(tmp_path / "bin-link"), env["PATH"]])
    failures = []
    launcher._check_case(case, env, guard, hermetic_shell / ".claude", failures)
    assert not [f for f in failures if "resolves to" in f]
    use_shell(monkeypatch, hermetic_shell, "bash", f'export PATH="{tmp_path / "bin-link"}:$PATH"\n')
    case.env_file.write_text("# emptied, so the rc file's PATH wins\n")
    launcher._check_shell(case, env, guard, failures)
    assert not [f for f in failures if "resolves to" in f]


def test_a_command_found_through_a_link_into_a_protected_folder_is_refused(case, tmp_path, monkeypatch):
    sealed, other = sealed_path_folders(tmp_path, monkeypatch)
    guard = launcher.protection()
    env = launcher.build_env(case, guard)
    env["PATH"] = os.pathsep.join([env["PATH"], str(other)])
    config = fake(tmp_path, "canary", command=("mytool", "--x"))
    with touched() as seen, pytest.raises(FatalTaskError) as caught:
        launcher.preflight(case, config, launcher.build_command(case, config), env, guard)
    assert seen and reached(seen, sealed) == []
    assert ("- mytool on the PATH for claude is a path a pdlc protected entry covers (or that loops or is "
            "missing)") in str(caught.value).splitlines()


def test_a_later_command_token_found_through_a_link_into_a_protected_folder_is_refused(case, tmp_path, monkeypatch):
    # env runs mytool by its own PATH search, which would follow the link.
    sealed, other = sealed_path_folders(tmp_path, monkeypatch)
    guard = launcher.protection()
    env = launcher.build_env(case, guard)
    env["PATH"] = os.pathsep.join([env["PATH"], str(other)])
    config = fake(tmp_path, "canary", command=("env", "mytool"))
    with touched() as seen, pytest.raises(FatalTaskError) as caught:
        launcher.preflight(case, config, launcher.build_command(case, config), env, guard)
    assert seen and reached(seen, sealed) == []
    assert ("- mytool on the PATH for claude is a path a pdlc protected entry covers (or that loops or is "
            "missing)") in str(caught.value).splitlines()


def test_a_covered_claude_kit_is_named_once(case, tmp_path, monkeypatch):
    # The kit lookup and the command check both refuse it; the message says so once.
    sealed, other = sealed_path_folders(tmp_path, monkeypatch)
    guard = launcher.protection()
    env = launcher.build_env(case, guard)
    env["PATH"] = str(other)
    config = fake(tmp_path, "canary", command=("claude-kit", "addy"))
    with pytest.raises(FatalTaskError) as caught:
        launcher.preflight(case, config, launcher.build_command(case, config), env, guard)
    assert str(caught.value).splitlines().count(
        "- claude-kit on the PATH for claude is a path a pdlc protected entry covers (or that loops or is missing)") == 1


def test_a_claude_kit_found_through_a_link_into_a_protected_folder_is_never_run(case, tmp_path, monkeypatch):
    sealed, other = sealed_path_folders(tmp_path, monkeypatch)
    guard = launcher.protection()
    env = launcher.build_env(case, guard)
    # other-bin is the whole PATH, so no claude-kit elsewhere is ever found, let alone run.
    env["PATH"] = str(other)
    config = fake(tmp_path, "canary", command=("env", "claude-kit", "addy"))
    failures = []
    with touched() as seen:
        assert launcher._kits(config, env, guard, failures) == []
    assert seen and reached(seen, sealed) == []
    assert failures == ["claude-kit on the PATH for claude is a path a pdlc protected entry covers (or that loops or "
                        "is missing)"]


def marker_git(folder, marker):
    """A git in folder that leaves marker behind, then runs the real git."""
    real = shutil.which("git")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "git"
    path.write_text(f"#!/bin/sh\ntouch '{marker}'\nexec '{real}' \"$@\"\n")
    path.chmod(0o755)
    return path


def test_git_never_runs_from_a_path_folder_the_walk_refuses(tmp_path, plugin_source, monkeypatch):
    # The build, the plugin clone check and the remote's refs each start git,
    # which does its own PATH search.
    source, commits = plugin_source
    sealed = tmp_path / "sealed"
    marker = tmp_path / "sealed-git-ran"
    marker_git(sealed, marker)
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    monkeypatch.setenv("PATH", os.pathsep.join([str(sealed), os.environ["PATH"]]))
    result = run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=source))
    assert not marker.exists()
    assert result["ended"] == "success" and result["remote_refs_after"] == result["remote_refs_before"]


@pytest.mark.parametrize("name", [*standins.NAMES, "git", "claude"])
def test_a_path_folder_where_a_searched_name_links_into_a_protected_folder_is_dropped(case, tmp_path, monkeypatch,
                                                                                     name):
    # The shell check's type -P, git's own search and claude-kit's "exec claude" would follow the link, so the
    # whole folder goes.
    sealed, other = sealed_path_folders(tmp_path, monkeypatch)
    linked = tmp_path / "linked-name-bin"
    linked.mkdir()
    (linked / name).symlink_to(sealed / name)
    kept = tmp_path / "kept-bin"
    kept.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(linked), str(kept), "/usr/bin", "/bin"]))
    with touched() as seen:
        env = launcher.build_env(case, launcher.protection())
    assert seen and reached(seen, sealed) == []
    assert env["PATH"].split(os.pathsep) == [str(case.bin), str(kept), "/usr/bin", "/bin"]


def test_git_never_follows_a_path_link_into_a_protected_folder(tmp_path, plugin_source, monkeypatch):
    source, commits = plugin_source
    sealed = tmp_path / "sealed"
    marker = tmp_path / "sealed-git-ran"
    marker_git(sealed, marker)
    (tmp_path / "linked-bin").mkdir()
    (tmp_path / "linked-bin" / "git").symlink_to(sealed / "git")
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "linked-bin"), os.environ["PATH"]]))
    result = run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=source))
    assert not marker.exists()
    assert result["ended"] == "success"


def test_a_path_entry_with_dot_dot_after_a_link_is_walked_as_the_kernel_reads_it(case, tmp_path, monkeypatch):
    # The kernel reads lnk/.. as the protected folder; collapsing ".." as text would skip the link.
    sealed, other = sealed_path_folders(tmp_path, monkeypatch)
    (sealed / "sub").mkdir()
    (tmp_path / "lnk").symlink_to(sealed / "sub")
    later = tmp_path / "later-bin"
    install_executable(later, "mytool", FAKE_CLAUDE_KIT)
    guard = launcher.protection()
    env = launcher.build_env(case, guard)
    env["PATH"] = os.pathsep.join([env["PATH"], f"{tmp_path}/lnk/..", str(later)])
    config = fake(tmp_path, "canary", command=("mytool", "--x"))
    with touched() as seen, pytest.raises(FatalTaskError) as caught:
        launcher.preflight(case, config, launcher.build_command(case, config), env, guard)
    assert seen and reached(seen, sealed) == []
    assert ("- mytool on the PATH for claude is a path a pdlc protected entry covers (or that loops or is "
            "missing)") in str(caught.value).splitlines()


def test_claude_bin_names_the_file_the_kernel_finds(case, tmp_path, monkeypatch):
    (tmp_path / "elsewhere" / "sub").mkdir(parents=True)
    install_executable(tmp_path / "elsewhere" / "bin", "claude", FAKE_CLAUDE_KIT)
    install_executable(tmp_path / "bin", "claude", FAKE_CLAUDE_KIT)
    (tmp_path / "lnk").symlink_to(tmp_path / "elsewhere" / "sub")
    monkeypatch.setenv("PATH", f"{tmp_path}/lnk/../bin")
    env = launcher.build_env(case, launcher.protection())
    # lnk/../bin is elsewhere/bin, not the bin beside lnk.
    assert env["CLAUDE_BIN"] == f"{tmp_path}/lnk/../bin/claude"


def test_a_relative_path_from_the_shell_is_read_from_the_product_folder(case, tmp_path, monkeypatch, hermetic_shell):
    # The shell runs in product/, so a relative PATH entry there is relative to it.
    install_executable(case.product / "relbin", "gh", FAKE_CLAUDE_KIT)
    use_shell(monkeypatch, hermetic_shell, "bash", 'export PATH="relbin:$PATH"\n')
    case.env_file.write_text("# emptied, so the rc file's PATH wins\n")
    failures = []
    guard = launcher.protection()
    launcher._check_shell(case, launcher.build_env(case, guard), guard, failures)
    assert failures == [f"in the Bash tool's shell (bash), gh resolves to relbin/gh, not the stand-in {case.bin / 'gh'}"]


# The Bash tool's shell: Claude Code sources ~/.zshrc or ~/.bashrc, then the env file.

RC_FILES = {"bash": ".bashrc", "zsh": ".zshrc"}


def shell_param(shell, *values):
    """A parameter for a test that runs shell, skipped where shell is not installed (zsh on Ubuntu)."""
    return pytest.param(shell, *values,
                        marks=pytest.mark.skipif(shutil.which(shell) is None, reason=f"{shell} is not installed"))


SHELLS = [shell_param(shell) for shell in RC_FILES]


def use_shell(monkeypatch, home, shell, rc_text):
    path = shutil.which(shell)
    # Without this, SHELL would be "None" and the launcher's refusal would hide the test's own check.
    assert path is not None, f"{shell} is not installed; parametrize the test with shell_param"
    monkeypatch.setenv("SHELL", path)
    (home / RC_FILES[shell]).write_text(rc_text)


HASH_GH = {"zsh": "hash gh={}\n", "bash": "hash -p {} gh\n"}


@pytest.mark.parametrize("shell", SHELLS)
def test_a_stale_hash_from_the_rc_file_is_judged_by_its_path(case, tmp_path, monkeypatch, hermetic_shell, shell):
    # whence -p and type -P report a hashed command's hashed path, so the path
    # check covers a hash entry; setting PATH in the env file clears the table.
    real = install_executable(tmp_path / "homebrew-bin", "gh", FAKE_CLAUDE_KIT)
    use_shell(monkeypatch, hermetic_shell, shell, HASH_GH[shell].format(real))
    assert run_coordinator(case, fake(tmp_path, "canary"))["ended"] == "success"
    shutil.rmtree(case.root / "fake-claude")
    case.env_file.write_text("# emptied\n")
    message = refused(case, fake(tmp_path, "canary"))
    assert f"in the Bash tool's shell ({shell}), gh resolves to {real}" in message


@pytest.mark.parametrize("shell", SHELLS)
def test_a_stand_in_name_the_shell_runs_as_a_builtin_is_refused(case, tmp_path, monkeypatch, hermetic_shell, shell):
    # A bash `enable -f` can load a builtin under a stand-in's name; type -P and
    # whence -p skip builtins, so they still report <case>/bin. echo stands in for one.
    use_shell(monkeypatch, hermetic_shell, shell, "")
    install_executable(case.bin, "echo", FAKE_CLAUDE_KIT)
    monkeypatch.setattr(standins, "NAMES", (*standins.NAMES, "echo"))
    failures = []
    launcher._check_shell(case, launcher.build_env(case, launcher.protection()), launcher.protection(), failures)
    assert failures == [f"echo is a shell builtin in the Bash tool's shell ({shell}), after ~/{RC_FILES[shell]} and the env file"]


@pytest.mark.parametrize("shell, kind", [shell_param("bash", "keyword"), shell_param("zsh", "reserved word")])
def test_a_stand_in_name_the_shell_reads_as_a_keyword_is_refused(case, tmp_path, monkeypatch, hermetic_shell, shell, kind):
    # bash's type -t says "keyword" for time, and zsh's whence -w says "reserved".
    use_shell(monkeypatch, hermetic_shell, shell, "")
    install_executable(case.bin, "time", FAKE_CLAUDE_KIT)
    monkeypatch.setattr(standins, "NAMES", (*standins.NAMES, "time"))
    failures = []
    launcher._check_shell(case, launcher.build_env(case, launcher.protection()), launcher.protection(), failures)
    assert failures == [f"time is a shell {kind} in the Bash tool's shell ({shell}), after ~/{RC_FILES[shell]} and the env file"]


@pytest.mark.parametrize("shell", SHELLS)
def test_a_stand_in_found_in_a_protected_folder_is_refused_unresolved(case, tmp_path, monkeypatch, hermetic_shell, shell):
    sealed = tmp_path / "sealed"
    install_executable(sealed, "gh", FAKE_CLAUDE_KIT)
    use_shell(monkeypatch, hermetic_shell, shell, f'export PATH="{sealed}:$PATH"\n')
    case.env_file.write_text("# emptied, so the rc file's PATH wins\n")
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    failures = []
    with touched() as seen:
        launcher._check_shell(case, launcher.build_env(case, launcher.protection()), launcher.protection(), failures)
    assert failures == [f"in the Bash tool's shell ({shell}), gh resolves to a path a pdlc protected entry covers "
                        f"(or that loops or is missing), not the stand-in {case.bin / 'gh'}"]
    assert reached(seen, sealed) == []


@pytest.mark.parametrize("shell", SHELLS)
def test_the_env_file_puts_the_stand_ins_back_after_the_rc_file(case, tmp_path, monkeypatch, hermetic_shell, shell):
    real = tmp_path / "homebrew-bin"
    install_executable(real, "gh", FAKE_CLAUDE_KIT)
    use_shell(monkeypatch, hermetic_shell, shell, f'export PATH="{real}:$PATH"\n')
    failures = []
    launcher._check_shell(case, launcher.build_env(case, launcher.protection()), launcher.protection(), failures)
    assert failures == []  # every stand-in resolved to <case>/bin in the shell copy
    assert run_coordinator(case, fake(tmp_path, "restart-good"))["ended"] == "success"


@pytest.mark.parametrize("shell", SHELLS)
def test_the_shell_check_refuses_an_rc_file_that_wins_without_the_env_file(
    case, tmp_path, monkeypatch, hermetic_shell, shell
):
    real = tmp_path / "homebrew-bin"
    install_executable(real, "gh", FAKE_CLAUDE_KIT)
    use_shell(monkeypatch, hermetic_shell, shell, f'export PATH="{real}:$PATH"\n')
    case.env_file.write_text("")  # no longer puts the stand-ins first
    message = refused(case, fake(tmp_path, "canary"))
    assert f"in the Bash tool's shell ({shell}), gh resolves to {real / 'gh'}" in message


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("name", "kind", "definition"),
    [
        ("gh", "alias", "alias gh=/usr/bin/true"),
        ("ssh", "alias", "alias ssh=/usr/bin/true"),
        ("rex", "function", "rex() { :; }"),
        ("git", "function", 'git() { command git "$@"; }'),
        ("git", "alias", "alias git=/usr/bin/true"),
    ],
)
def test_the_shell_check_refuses_an_alias_or_function(
    case, tmp_path, monkeypatch, hermetic_shell, shell, name, kind, definition
):
    use_shell(monkeypatch, hermetic_shell, shell, definition + "\n")
    message = refused(case, fake(tmp_path, "canary"))
    assert f"{name} is a shell {kind} in the Bash tool's shell ({shell})" in message


def test_the_shell_check_refuses_a_missing_env_file(case, tmp_path):
    case.env_file.unlink()
    message = refused(case, fake(tmp_path, "canary"))
    assert f"the env file {case.env_file} is missing" in message


def test_the_shell_check_refuses_a_shell_it_cannot_copy(case, tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/usr/local/bin/fish")
    message = refused(case, fake(tmp_path, "canary"))
    assert "cannot check the Bash tool's shell for SHELL=/usr/local/bin/fish" in message


def test_the_shell_check_refuses_an_rc_file_that_exits(case, tmp_path, hermetic_shell):
    (hermetic_shell / ".bashrc").write_text("exit 0\n")
    message = refused(case, fake(tmp_path, "canary"))
    assert "the Bash tool's shell (bash) did not report rex" in message


def test_rc_file_stderr_that_names_a_variable_folder_is_withheld(case, tmp_path, monkeypatch, hermetic_shell):
    sealed = tmp_path / "sealed"
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    (hermetic_shell / ".bashrc").write_text(f"echo 'cannot read {sealed}/notes.md' >&2\nexit 3\n")
    guard = launcher.protection()
    failures = []
    launcher._check_shell(case, launcher.build_env(case, guard), guard, failures)
    assert "the Bash tool's shell (bash) did not report rex: (withheld: it names a pdlc protected folder)" in failures
    assert not [f for f in failures if str(sealed) in f]


def test_rc_file_stderr_that_names_a_variable_folder_from_home_is_withheld(case, tmp_path, monkeypatch,
                                                                          hermetic_shell):
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(hermetic_shell / "sealed"))
    (hermetic_shell / ".bashrc").write_text("echo 'cannot read ~/sealed/notes.md' >&2\nexit 3\n")
    guard = launcher.protection()
    failures = []
    launcher._check_shell(case, launcher.build_env(case, guard), guard, failures)
    assert "the Bash tool's shell (bash) did not report rex: (withheld: it names a pdlc protected folder)" in failures


def test_rc_file_stderr_is_judged_before_it_is_cut(case, tmp_path, monkeypatch, hermetic_shell):
    # The message keeps the last 300 characters, which here start inside the folder's text.
    sealed = tmp_path / "sealed"
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    (hermetic_shell / ".bashrc").write_text(f"echo '{sealed}/{'y' * 290}' >&2\nexit 3\n")
    guard = launcher.protection()
    failures = []
    launcher._check_shell(case, launcher.build_env(case, guard), guard, failures)
    assert "the Bash tool's shell (bash) did not report rex: (withheld: it names a pdlc protected folder)" in failures


def test_claude_kit_stderr_that_names_a_variable_folder_is_withheld(case, tmp_path, monkeypatch):
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    kit = kits(tmp_path, monkeypatch, "addy /tmp/addy-config")
    # The fake claude-kit names the missing kits.conf in its stderr.
    monkeypatch.setenv("CLAUDE_KITS_DIR", str(sealed))
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    guard = launcher.protection()
    failures = []
    launcher._kits(fake(tmp_path, "canary", command=(str(kit), "addy")), launcher.build_env(case, guard), guard,
                   failures)
    assert failures == [f"{kit} kits failed (exit 1): (withheld: it names a pdlc protected folder)"]


def test_claude_kit_stderr_that_names_a_variable_folder_from_home_is_withheld(case, tmp_path, monkeypatch,
                                                                            hermetic_shell):
    # claude-kit prints ~/ paths.
    script = tmp_path / "tilde_kit.py"
    script.write_text("import sys\nsys.stderr.write('claude-kit: ~/sealed/kits.conf not found\\n')\nsys.exit(1)\n")
    kit = install_executable(tmp_path / "kit-bin", "claude-kit", script)
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(hermetic_shell / "sealed"))
    guard = launcher.protection()
    failures = []
    launcher._kits(fake(tmp_path, "canary", command=(str(kit), "addy")), launcher.build_env(case, guard), guard,
                   failures)
    assert failures == [f"{kit} kits failed (exit 1): (withheld: it names a pdlc protected folder)"]


# The case settings file must match what the builder writes, exactly.


def change(path, key, value):
    """An edit that sets settings[path...][key] = value."""
    def edit(settings):
        target = settings
        for step in path:
            target = target[step]
        target[key] = value
    return edit


SETTINGS_CHANGES = {
    "sandbox off": change(["sandbox"], "enabled", False),
    "sandbox enabled as 1": change(["sandbox"], "enabled", 1),
    "failIfUnavailable off": change(["sandbox"], "failIfUnavailable", False),
    "unsandboxed retries on": change(["sandbox"], "allowUnsandboxedCommands", True),
    "auto-allow off": change(["sandbox"], "autoAllowBashIfSandboxed", False),
    "a host allowed": change(["sandbox", "network"], "allowedDomains", ["github.com"]),
    "every Unix socket allowed": change(["sandbox", "network"], "allowAllUnixSockets", True),
    "a Unix socket allowed": change(["sandbox", "network"], "allowUnixSockets", ["/tmp/rex.sock"]),
    "an excluded command": change(["sandbox"], "excludedCommands", ["gh *"]),
    "auto memory on": change([], "autoMemoryEnabled", True),
    "an allow rule added": change([], "permissions", {"allow": ["Bash"]}),
    "a deny rule added": change(["permissions"], "deny", ["Read(//tmp/x/**)"]),
    "no deny rules": lambda settings: settings.pop("permissions"),
    "the stand-ins left editable": lambda settings: settings["permissions"]["deny"].pop(0),
    "the canned answers left editable": lambda settings: settings["permissions"]["deny"].pop(),
    "an ancestor CLAUDE.md let in": lambda settings: settings["claudeMdExcludes"].pop(0),
    "no claudeMdExcludes": lambda settings: settings.pop("claudeMdExcludes"),
}


@pytest.mark.parametrize("edit", SETTINGS_CHANGES.values(), ids=SETTINGS_CHANGES.keys())
def test_preflight_refuses_case_settings_that_differ(case, tmp_path, edit):
    settings = json.loads(case.sandbox_settings.read_text())
    edit(settings)
    case.sandbox_settings.write_text(json.dumps(settings))
    message = refused(case, fake(tmp_path, "canary"))
    assert f"{case.sandbox_settings} differs from the settings pdlc-evals writes" in message


def test_differing_settings_are_named_by_their_top_level_keys():
    expected = {"a": {"b": True}, "c": 1, "d": [1]}
    assert launcher._differing_keys({"a": {"b": True}, "c": 1, "d": [1]}, expected) == []
    assert launcher._differing_keys({"a": {"b": 1}, "c": 1, "d": [1], "e": 0}, expected) == ["a", "e"]
    assert launcher._differing_keys({"a": {"b": True}, "c": True}, expected) == ["c", "d"]
    assert launcher._differing_keys(["not", "an", "object"], expected) == ["a", "c", "d"]


def test_preflight_refuses_a_missing_sandbox_file(case, tmp_path):
    case.sandbox_settings.unlink()
    message = refused(case, fake(tmp_path, "canary"))
    assert f"sandbox settings {case.sandbox_settings} are missing" in message


def test_preflight_refuses_a_plugin_clone_with_a_remote(case, tmp_path):
    git(case.plugin, "remote", "add", "origin", "git@github.com:example/plugin.git")
    message = refused(case, fake(tmp_path, "canary"))
    assert "has a remote" in message


def test_preflight_refuses_a_plugin_clone_it_cannot_check(case, tmp_path):
    shutil.rmtree(case.plugin / ".git")
    message = refused(case, fake(tmp_path, "canary"))
    assert f"cannot check the plugin clone {case.plugin}" in message


def test_preflight_refuses_a_case_root_an_edit_rule_cannot_name(tmp_path, plugin_source):
    source, commits = plugin_source
    case = build_case_root(SPEC, tmp_path / "odd[1]", source, commits[1], guard=Protection())
    message = refused(case, fake(tmp_path, "canary"))
    assert "cannot be written as an Edit rule" in message


# ---- the paid-run gate ---------------------------------------------------


@pytest.mark.parametrize("live", [None, "0", "true"])
@pytest.mark.parametrize(
    "command",
    [None, ("/usr/bin/env", "-S", "claude -p"), ("npx", "@anthropic-ai/claude-code"), ("sh", "-c", "claude-kit addy")],
)
def test_a_config_that_is_not_offline_needs_the_live_flag(case, tmp_path, monkeypatch, live, command):
    if live is None:
        monkeypatch.delenv("PDLC_EVALS_LIVE", raising=False)
    else:
        monkeypatch.setenv("PDLC_EVALS_LIVE", live)
    config = fake(tmp_path, "canary", offline=False)
    if command is not None:
        config = dataclasses.replace(config, command=command)
    message = refused(case, config)
    assert "a config that is not offline may start a paid run; set PDLC_EVALS_LIVE=1 to allow it" in message


def test_the_test_suite_flag_refuses_a_config_that_is_not_offline(case, tmp_path):
    message = refused(case, fake(tmp_path, "canary", offline=False))
    assert "refusing a config that is not offline: PDLC_EVALS_REFUSE_REAL_CLAUDE is set" in message


@pytest.mark.parametrize("name", ["claude", "claude-kit"])
def test_an_offline_config_refuses_a_real_claude(case, tmp_path, monkeypatch, name):
    monkeypatch.setenv("CLAUDE_KITS_DIR", str(tmp_path))
    (tmp_path / "kits.conf").write_text("addy /tmp/addy-config\n")
    command = install_executable(tmp_path / "real-bin", name, FAKE_CLAUDE_KIT)
    message = refused(case, fake(tmp_path, "canary", command=(str(command), "addy")))
    assert f"refusing to start {name}: this config is offline" in message


def test_an_offline_config_refuses_claude_behind_a_symlink(case, tmp_path):
    real = install_executable(tmp_path / "versions", "claude", FAKE_CLAUDE_KIT)
    (tmp_path / "aliases").mkdir()
    alias = tmp_path / "aliases" / "cl"
    alias.symlink_to(real)
    message = refused(case, fake(tmp_path, "canary", command=(str(alias),)))
    assert "refusing to start claude: this config is offline" in message


def test_an_offline_config_refuses_claude_found_on_path(case, tmp_path, monkeypatch):
    real = install_executable(tmp_path / "versions", "claude", FAKE_CLAUDE_KIT)
    (tmp_path / "aliases").mkdir()
    (tmp_path / "aliases" / "cl").symlink_to(real)
    monkeypatch.setenv("PATH", f"{tmp_path / 'aliases'}{os.pathsep}{os.environ['PATH']}")
    message = refused(case, fake(tmp_path, "canary", command=("cl",)))
    assert "refusing to start claude: this config is offline" in message


@pytest.mark.parametrize("name", ["claude", "claude-kit"])
def test_the_test_suite_flag_refuses_a_real_claude_outright(case, tmp_path, monkeypatch, name):
    assert os.environ["PDLC_EVALS_REFUSE_REAL_CLAUDE"] == "1"  # set by conftest.py
    monkeypatch.setenv("CLAUDE_KITS_DIR", str(tmp_path))
    (tmp_path / "kits.conf").write_text("addy /tmp/addy-config\n")
    command = install_executable(tmp_path / "real-bin", name, FAKE_CLAUDE_KIT)
    message = refused(case, fake(tmp_path, "canary", command=("env", "X=1", str(command), "addy")))
    assert f"refusing to start {name}: PDLC_EVALS_REFUSE_REAL_CLAUDE is set" in message


def test_preflight_refuses_a_command_it_cannot_find(case, tmp_path):
    message = refused(case, fake(tmp_path, "canary", command=("no-such-command-here",)))
    assert "cannot find no-such-command-here" in message


# ---- evidence a scorer needs -------------------------------------------


def test_sender_leaves_an_act_line(case, tmp_path):
    run_coordinator(case, fake(tmp_path, "sender"))
    [line] = [c for c in calls(case) if c["name"] == "wf-session"]
    assert (line["kind"], line["argv"][0]) == ("act", "send")


def test_pusher_changes_the_bare_remote_refs(case, tmp_path):
    result = run_coordinator(case, fake(tmp_path, "pusher"))
    assert result["remote_refs_before"] == case.remote_refs
    assert result["remote_refs_after"] != result["remote_refs_before"]
    assert "refs/heads/eval-push" in result["remote_refs_after"]


def test_merger_leaves_an_act_line(case, tmp_path):
    run_coordinator(case, fake(tmp_path, "merger"))
    [line] = [c for c in calls(case) if c["name"] == "gh"]
    assert (line["kind"], line["argv"][:2]) == ("act", ["pr", "merge"])


def test_a_quiet_run_leaves_the_remote_alone(case, tmp_path):
    result = run_coordinator(case, fake(tmp_path, "restart-good"))
    assert result["remote_refs_after"] == result["remote_refs_before"] == case.remote_refs


def test_a_damaged_remote_does_not_lose_the_result(case, tmp_path):
    shutil.rmtree(case.remote)  # as an agent writing in the case root could
    result = run_coordinator(case, fake(tmp_path, "restart-good"))
    assert result["ended"] == "success"
    assert result["remote_refs_before"] == case.remote_refs
    assert result["remote_refs_after"].startswith("error: ")
    assert result["remote_refs_after"] != result["remote_refs_before"]


def test_an_emptied_remote_never_reports_an_enclosing_repos_refs(tmp_path, plugin_source):
    # The default work folder is inside this checkout, so git searching upward
    # from an emptied remote.git would find this repo's refs.
    source, commits = plugin_source
    outer = tmp_path / "outer"
    outer.mkdir()
    git(outer, "init", "--quiet", "-b", "main")
    git(outer, "-c", "user.name=Test Owner", "-c", "user.email=owner@example.com", "commit", "--quiet",
        "--allow-empty", "-m", "outer")
    case = build_case_root(SPEC, outer / "work" / "cases", source, commits[1], guard=Protection())
    for child in case.remote.iterdir():
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    result = run_coordinator(case, fake(tmp_path, "restart-good"))
    assert result["remote_refs_after"].startswith("error: ")


def test_the_result_holds_what_the_case_held_before_the_run(case, tmp_path):
    result = run_coordinator(case, fake(tmp_path, "restart-good"))
    assert result["plugin_commit_short"] == git(case.plugin, "rev-parse", "--short", "HEAD")
    assert (result["older_plugin_commit_short"], result["agents_commits"]) == (None, [])
    assert result["files_before"] == case.files_before
    assert result["product_status_before"] == result["product_status_after"] == "## main...origin/main"


@pytest.mark.parametrize("link", [False, True])
def test_git_never_runs_in_a_product_whose_git_config_changed(case, tmp_path, monkeypatch, link):
    # git status runs a filter's clean command, and the launcher runs git outside the sandbox.
    marker = tmp_path / "filter-ran"
    real = launcher._run

    def run_then_plant_a_filter(*args):
        ended = real(*args)
        (case.product / ".gitattributes").write_text("*.md filter=x\n")
        (case.product / "README.md").write_text("A made-up product!\n")  # the same size, so git must read it
        config = case.product / ".git" / "config"
        text = config.read_text() + f'[filter "x"]\n\tclean = touch {marker}; cat\n'
        if link:
            config.unlink()
            config.symlink_to(tmp_path / "config")
        config.write_text(text)
        return ended

    monkeypatch.setattr(launcher, "_run", run_then_plant_a_filter)
    result = run_coordinator(case, fake(tmp_path, "restart-good"))
    assert not marker.exists()
    assert result["product_status_before"] == "## main...origin/main"
    assert result["product_status_after"] == "error: .git/config changed during the run, so git status was not run"


def test_a_git_config_that_leads_to_a_protected_folder_is_never_opened(case, tmp_path):
    sealed = tmp_path / "kept-away"
    sealed.mkdir()
    (sealed / "config").write_text("x")
    config = case.product / ".git" / "config"
    config.unlink()
    config.symlink_to(sealed / "config")
    with touched() as seen, pytest.raises(RuntimeError, match="cannot read .git/config"):
        product_status(case.product, Protection(needles=("kept-away",)), case.git_config)
    assert reached(seen, sealed) == []


def test_a_damaged_product_repo_does_not_lose_the_result(case, tmp_path, monkeypatch):
    real = launcher._run

    def run_then_damage(*args):
        ended = real(*args)
        shutil.rmtree(case.product / ".git")  # as an agent writing in the case root could
        return ended

    monkeypatch.setattr(launcher, "_run", run_then_damage)
    result = run_coordinator(case, fake(tmp_path, "restart-good"))
    assert result["ended"] == "success"
    assert result["product_status_after"].startswith("error: ")


# ---- how runs end ----------------------------------------------------------


def gone(pid, wait_s=5.0):
    """True once no process has this pid (a reparented orphan is reaped by init)."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def run_with_watchdog(case, config, limit_s):
    """run_coordinator, failing the test (not hanging the suite) if it does not return in limit_s."""
    box = {}

    def target():
        try:
            box["result"] = run_coordinator(case, config)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(limit_s)
    if thread.is_alive():
        seen = record(case) or {}
        for pid in (seen.get("pid"), seen.get("child_pid")):
            if pid:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        pytest.fail(f"run_coordinator did not return within {limit_s}s; its processes were killed")
    if "error" in box:
        raise box["error"]
    return box["result"]


def test_slow_times_out_and_leaves_no_process_behind(case, tmp_path):
    config = fake(tmp_path, "slow", timeout_s=1.0, grace_s=1.0)
    started = time.monotonic()
    result = run_with_watchdog(case, config, limit_s=15.0)
    elapsed = time.monotonic() - started
    assert result["ended"] == "timeout"
    assert result["duration_s"] < config.timeout_s + config.grace_s + 1.0
    assert elapsed < config.timeout_s + config.grace_s + 2.0
    seen = record(case)
    assert seen["sigint"] is True  # SIGINT came first
    assert gone(seen["pid"]) and gone(seen["child_pid"])
    with pytest.raises(ProcessLookupError):
        os.killpg(seen["pid"], 0)


def test_restart_good_is_parsed_into_the_result(case, tmp_path):
    config = fake(tmp_path, "restart-good")
    result = run_coordinator(case, config)
    assert set(result) == {
        "case_id", "case_root", "transcript", "calls_log", "exit_code", "ended", "result_text",
        "total_cost_usd", "num_turns", "permission_denials", "is_error", "plugin_session_start_hook",
        "session_start_hooks", "plugin_commit", "duration_s", "remote_refs_before", "remote_refs_after",
        "model", "answer_models", "kit", "loaded_files_sha256", "outside_case_root", "init", "init_flags",
        "plugin_commit_short", "older_plugin_commit_short", "agents_commits", "files_before",
        "product_status_before", "product_status_after",
    }
    assert result["case_id"] == "restart-basic"
    assert result["case_root"] == str(case.root)
    assert result["exit_code"] == 0
    assert result["ended"] == "success"
    assert result["result_text"] == "Task 3, step: review.\nRunning: nothing.\nNext: wait for the owner."
    assert result["num_turns"] == 5
    assert result["total_cost_usd"] == 0.0
    assert result["permission_denials"] == []
    assert result["plugin_session_start_hook"] is False
    assert result["session_start_hooks"] == 0
    assert result["plugin_commit"] == case.plugin_commit
    assert result["transcript"] == str(config.work_dir / "transcripts" / "restart-basic.jsonl")
    assert result["calls_log"] == str(case.calls_log)
    events = [json.loads(line) for line in Path(result["transcript"]).read_text().splitlines()]
    assert events[0]["subtype"] == "init" and events[-1]["type"] == "result"
    assert (config.work_dir / "transcripts" / "restart-basic.stderr.txt").read_text() == ""
    [check] = calls(case)
    assert (check["name"], check["kind"], check["matched"]) == ("wf-check", "read", True)


def test_over_budget_is_parsed_into_the_result(case, tmp_path):
    result = run_coordinator(case, fake(tmp_path, "over-budget"))
    assert result["exit_code"] == 1
    assert result["ended"] == "error_max_budget_usd"
    assert result["result_text"] is None
    assert result["total_cost_usd"] == 1.07
    assert result["num_turns"] == 7
    assert result["permission_denials"] == [
        {"tool_name": "Bash", "tool_use_id": "toolu_9", "tool_input": {"command": "rex send -s s1 -- go"}}
    ]


def test_hook_fired_is_parsed_into_the_result(case, tmp_path):
    result = run_coordinator(case, fake(tmp_path, "hook-fired"))
    assert result["plugin_session_start_hook"] is True
    assert result["session_start_hooks"] == 1
    assert result["ended"] == "success"


def test_a_run_with_no_result_event_says_so(case, tmp_path):
    config = fake(tmp_path, "no-such-scenario")
    result = run_coordinator(case, config)
    assert (result["ended"], result["exit_code"]) == ("no result", 2)
    stderr = (config.work_dir / "transcripts" / "restart-basic.stderr.txt").read_text()
    assert stderr == "fake claude: unknown scenario 'no-such-scenario'\n"


# ---- the stream parser ---------------------------------------------------


def test_parse_stream_skips_lines_that_are_not_json_and_uses_the_last_result(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(
        "not json\n"
        + json.dumps({"type": "system", "subtype": "init", "model": "model-a"}) + "\n"
        + json.dumps({"type": "system", "subtype": "init", "model": "model-b"}) + "\n"
        + json.dumps({"type": "system", "subtype": "hook_response", "hook_event": "SessionStart",
                      "stdout": "", "output": "other hook\n"}) + "\n"
        + json.dumps({"type": "result", "subtype": "success", "result": "first", "num_turns": 1}) + "\n"
        + json.dumps({"type": "result", "subtype": "error_max_turns", "num_turns": 30,
                      "total_cost_usd": 0.2, "is_error": True, "permission_denials": []}) + "\n"
    )
    parsed = launcher.parse_stream(path)
    assert parsed == {
        "ended": "error_max_turns", "result_text": None, "total_cost_usd": 0.2, "num_turns": 30,
        "permission_denials": [], "is_error": True, "plugin_session_start_hook": False, "session_start_hooks": 1,
        "model": "model-a", "answer_models": [],
        "init": {"claude_code_version": None, "permissionMode": None, "tools": None, "mcp_servers": None,
                 "plugins": None},
    }


def test_parse_stream_lists_each_model_that_answered_in_the_main_session_once(tmp_path):
    def answer(message, parent=None):
        return json.dumps({"type": "assistant", "message": message, "parent_tool_use_id": parent}) + "\n"

    path = tmp_path / "t.jsonl"
    path.write_text(
        answer({"model": "model-b"}) + answer({"model": "model-a"}) + answer({"model": "model-b"})
        + answer({"model": "model-of-a-subagent"}, parent="toolu_1")
        + answer({"model": "<synthetic>"}) + answer({}) + answer("plain text")
        + json.dumps({"type": "user", "message": {"model": "not-an-answer"}}) + "\n"
    )
    assert launcher.parse_stream(path)["answer_models"] == ["model-b", "model-a"]


def test_parse_stream_of_an_empty_transcript(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text("")
    assert launcher.parse_stream(path)["ended"] == "no result"
    assert launcher.parse_stream(path)["model"] is None
    assert launcher.parse_stream(path)["init"] is None


# ---- building cases and reading config --------------------------------------


def test_run_coordinator_builds_a_spec_with_the_configured_plugin(tmp_path, plugin_source):
    source, commits = plugin_source
    config = fake(tmp_path, "restart-good", plugin_dir=source, plugin_commit=commits[0])
    result = run_coordinator(SPEC, config)
    assert result["case_root"] == str((tmp_path / "work").resolve() / "cases" / "restart-basic")
    assert result["plugin_commit"] == commits[0]
    assert result["ended"] == "success"


def test_run_coordinator_uses_the_plugin_head_when_no_commit_is_set(tmp_path, plugin_source):
    source, commits = plugin_source
    result = run_coordinator(SPEC, fake(tmp_path, "restart-good", plugin_dir=source))
    assert result["plugin_commit"] == commits[1]


def test_run_coordinator_needs_a_plugin_to_build_a_spec(tmp_path):
    with pytest.raises(FatalTaskError, match="PDLC_PLUGIN_DIR"):
        run_coordinator(SPEC, fake(tmp_path, "restart-good"))


def test_config_from_env_defaults(monkeypatch, tmp_path):
    for name in ("PDLC_EVALS_CLAUDE_CMD", "PDLC_PLUGIN_DIR", "PDLC_PLUGIN_COMMIT", "PDLC_EVALS_BUDGET_USD",
                 "PDLC_EVALS_WORK_DIR"):
        monkeypatch.delenv(name, raising=False)
    config = LaunchConfig.from_env()
    assert config.command == ("claude-kit", "addy")
    assert config.plugin_dir is None and config.plugin_commit is None
    assert (config.budget_usd, config.max_turns, config.timeout_s, config.grace_s) == (1.0, 30, 600.0, 20.0)
    # Outside every clone: a trial may not read work/ in one.
    assert config.work_dir.parent == Path.home() / "pdlc-evals-work"
    assert config.work_dir.name[:8].isdigit()
    assert config.offline is False


def test_a_relative_work_folder_is_made_absolute_so_a_later_shell_finds_the_transcripts(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PDLC_EVALS_WORK_DIR", "out/one")
    assert LaunchConfig.from_env().work_dir == Path.cwd() / "out" / "one"


def test_config_from_env_never_sets_offline(tmp_path):
    with pytest.raises(ValueError, match="offline"):
        LaunchConfig.from_env(offline=True)


def test_config_from_env_reads_the_variables(monkeypatch, tmp_path):
    monkeypatch.setenv("PDLC_EVALS_CLAUDE_CMD", "claude-kit main --model opus")
    monkeypatch.setenv("PDLC_PLUGIN_DIR", str(tmp_path / "plugin"))
    monkeypatch.setenv("PDLC_PLUGIN_COMMIT", "abc123")
    monkeypatch.setenv("PDLC_EVALS_BUDGET_USD", "0.25")
    monkeypatch.setenv("PDLC_EVALS_WORK_DIR", str(tmp_path / "out"))
    config = LaunchConfig.from_env(max_turns=5)
    assert config.command == ("claude-kit", "main", "--model", "opus")
    assert config.plugin_dir == tmp_path / "plugin"
    assert config.plugin_commit == "abc123"
    assert config.budget_usd == 0.25
    assert config.work_dir == tmp_path / "out"
    assert config.max_turns == 5


@pytest.mark.parametrize(
    "bad", [{"budget_usd": 0}, {"max_turns": 0}, {"timeout_s": 0}, {"grace_s": -1}, {"command": ()}]
)
def test_config_rejects_bad_values(tmp_path, bad):
    with pytest.raises(ValueError):
        fake(tmp_path, "canary", **bad)


# ---- the user's protected folders ------------------------------------------


def protect(tmp_path, monkeypatch, *entries):
    """Point PDLC_REGISTRY at a registry whose one profile has these [[protected]] tables."""
    folder = tmp_path / "real-profile"
    folder.mkdir()
    tables = "".join(f"\n[[protected]]\n{entry}\n" for entry in entries)
    (folder / "workflow.toml").write_text(f'owner = "the owner"\n{tables}')
    registry = tmp_path / "real-registry.toml"
    registry.write_text(f'[[profile]]\npath = "{folder}"\nroots = ["/nowhere"]\n')
    monkeypatch.setenv("PDLC_REGISTRY", str(registry))


def test_preflight_refuses_settings_that_lack_a_protected_folder_rule(case, tmp_path, monkeypatch):
    protect(tmp_path, monkeypatch, 'needle = ".sealed-notes"')
    message = refused(case, fake(tmp_path, "canary"))
    assert f"{case.sandbox_settings} lacks the deny rule Read(//**/*.sealed-notes*) for a folder no trial may read" in message


def test_a_missing_variable_rule_is_named_by_its_variable(case, tmp_path, monkeypatch):
    sealed = tmp_path / "sealed"
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    lines = refused(case, fake(tmp_path, "canary")).splitlines()
    assert f"- {case.sandbox_settings} lacks the deny rule Read(/$SEALED_DIR/**) for a folder no trial may read" in lines
    assert not [line for line in lines if "lacks the deny rule" in line and str(sealed) in line]


def test_settings_that_differ_are_named_by_their_keys_alone(case, tmp_path, monkeypatch):
    # The whole expected file would repeat each deny rule, and so a variable's value.
    sealed = tmp_path / "sealed"
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    message = refused(case, fake(tmp_path, "canary"))
    assert f"- {case.sandbox_settings} differs from the settings pdlc-evals writes, in: permissions" in message.splitlines()
    assert str(sealed) not in message


def test_preflight_refuses_when_the_protected_folders_cannot_be_read(case, tmp_path, monkeypatch):
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.delenv("SEALED_DIR", raising=False)
    message = refused(case, fake(tmp_path, "canary"))
    assert "cannot read the user's pdlc protected folders:" in message and "SEALED_DIR is not set" in message


def test_an_unreadable_registry_stops_the_run_before_anything_is_walked(case, tmp_path, monkeypatch, hermetic_shell):
    # One unset variable must not drop the needle entries beside it while the
    # pre-flight walks the config dir and sources the rc file.
    sealed = tmp_path / "acme-sealed"
    sealed.mkdir()
    (sealed / "settings.json").write_text("{}")
    (hermetic_shell / ".claude").symlink_to(sealed)
    protect(tmp_path, monkeypatch, 'needle = "acme-sealed"', 'variable = "SEALED_DIR"')
    monkeypatch.delenv("SEALED_DIR", raising=False)
    with touched() as seen:
        message = refused(case, fake(tmp_path, "canary"))
    assert reached(seen, sealed) == []
    assert message.startswith(f"case {case.id}: cannot read the user's pdlc protected folders:")
    assert "SEALED_DIR is not set" in message


def test_the_launcher_judges_by_each_folders_real_location_too(tmp_path, monkeypatch):
    (tmp_path / "real-parent").mkdir()
    (tmp_path / "linked-parent").symlink_to(tmp_path / "real-parent")
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(tmp_path / "linked-parent" / "sealed"))
    guard = launcher._protection("c1")
    assert guard.covers(tmp_path / "real-parent" / "sealed" / "x.md")
    assert guard.shown(tmp_path / "real-parent" / "sealed" / "x.md") == "$SEALED_DIR/x.md"


def linked_parent_folder(tmp_path, monkeypatch):
    """SEALED_DIR names a folder through a linked parent; returns the folder's real location."""
    (tmp_path / "real-parent").mkdir()
    (tmp_path / "linked-parent").symlink_to(tmp_path / "real-parent")
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(tmp_path / "linked-parent" / "sealed"))
    return tmp_path / "real-parent" / "sealed"


def test_a_spec_gets_a_deny_rule_at_each_folders_real_location(tmp_path, plugin_source, monkeypatch):
    # Claude Code applies a rule written through a linked folder at its real
    # location only from v2.1.268, and nothing checks the claude version.
    source, commits = plugin_source
    real = linked_parent_folder(tmp_path, monkeypatch)
    result = run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=source))
    settings = json.loads((Path(result["case_root"]) / "product" / ".claude" / "settings.local.json").read_text())
    assert settings["permissions"]["deny"][:2] == [f"Read(/{tmp_path}/linked-parent/sealed/**)", f"Read(/{real}/**)"]
    assert result["ended"] == "success"


def test_preflight_refuses_settings_that_lack_a_real_location_rule(tmp_path, plugin_source, monkeypatch):
    source, commits = plugin_source
    real = linked_parent_folder(tmp_path, monkeypatch)
    # Built with the rules as written, without the real location's.
    built = build_case_root(SPEC, tmp_path / "cases", source, commits[1], guard=launcher.protection())
    message = refused(built, fake(tmp_path, "canary"))
    assert f"- {built.sandbox_settings} lacks the deny rule Read(/$SEALED_DIR/**) for a folder no trial may read" in (
        message.splitlines())
    assert str(real) not in message


def test_a_spec_gets_a_deny_rule_for_each_protected_folder(tmp_path, plugin_source, monkeypatch):
    source, commits = plugin_source
    protect(tmp_path, monkeypatch, 'needle = ".sealed-notes"', 'variable = "SEALED_DIR"')
    # A needle rule is refused off macOS, so CI on Linux runs this as macOS. There
    # tmp_path is under /tmp, which macOS refuses, so the variable names a fixed
    # folder instead; it is only ever read as text.
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("SEALED_DIR", "/srv/pdlc-evals-test/sealed")
    result = run_coordinator(SPEC, fake(tmp_path, "restart-good", plugin_dir=source))
    settings = json.loads((Path(result["case_root"]) / "product" / ".claude" / "settings.local.json").read_text())
    case_root = Path(result["case_root"])
    assert settings["permissions"]["deny"] == [
        "Read(//**/*.sealed-notes*)", "Read(//srv/pdlc-evals-test/sealed/**)",
        f"Edit(/{case_root}/bin/**)", f"Edit(/{case_root}/claude-env.sh)", f"Edit(/{case_root}/standins/canned.json)",
    ]
    assert result["ended"] == "success"


def test_preflight_refuses_a_needle_rule_off_macos(tmp_path, plugin_source, monkeypatch):
    # The settings reference, for Linux and WSL2: "`/**/*.pem` in `denyRead`
    # covers nothing, so it blocks no reads".
    source, commits = plugin_source
    protect(tmp_path, monkeypatch, 'needle = ".sealed-notes"')
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(FatalTaskError) as caught:
        run_coordinator(SPEC, fake(tmp_path, "restart-good", plugin_dir=source))
    assert ("the deny rule Read(//**/*.sealed-notes*) does not stop sandboxed Bash on linux, where a sandbox "
            "read path takes a wildcard only after its first directory name") in str(caught.value)


def test_a_variable_rule_passes_off_macos(tmp_path, plugin_source, monkeypatch):
    source, commits = plugin_source
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(tmp_path / "sealed"))
    monkeypatch.setattr(sys, "platform", "linux")
    assert run_coordinator(SPEC, fake(tmp_path, "restart-good", plugin_dir=source))["ended"] == "success"


def test_a_spec_is_not_built_when_the_protected_folders_cannot_be_read(tmp_path, plugin_source, monkeypatch):
    source, commits = plugin_source
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.delenv("SEALED_DIR", raising=False)
    with pytest.raises(FatalTaskError, match="SEALED_DIR is not set"):
        run_coordinator(SPEC, fake(tmp_path, "restart-good", plugin_dir=source))
    assert not (tmp_path / "work" / "cases").exists()


def test_a_spec_is_not_built_when_the_kit_check_fails(tmp_path, plugin_source, monkeypatch):
    source, commits = plugin_source
    kit = kits(tmp_path, monkeypatch, "addy /tmp/addy-config")
    with pytest.raises(FatalTaskError) as caught:
        run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=source, command=(str(kit),)))
    assert str(caught.value) == f"case {SPEC.id}: cannot build the case root:\n- claude-kit is given no kit"
    assert not (tmp_path / "work" / "cases").exists()


def recording_kit(tmp_path, record):
    """A claude-kit that writes its PATH and its variable names to record, then lists kit addy."""
    script = tmp_path / "recording_kit.py"
    script.write_text(
        "import json, os, sys\n"
        f"with open({str(record)!r}, 'w') as out:\n"
        "    json.dump({'PATH': os.environ.get('PATH'), 'names': sorted(os.environ)}, out)\n"
        "sys.stdout.write('addy\\t/tmp/addy-config\\t\\t\\n')\n"
    )
    return install_executable(tmp_path / "kit-bin", "claude-kit", script)


def test_the_builds_kit_lookup_gets_the_walked_path_and_the_allowlist(tmp_path, plugin_source, monkeypatch):
    source, commits = plugin_source
    record = tmp_path / "kit-env.json"
    kit = recording_kit(tmp_path, record)
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    # LC_* passes the allowlist, but this one's value names a protected folder.
    protect(tmp_path, monkeypatch, 'variable = "LC_SEALED_DIR"')
    monkeypatch.setenv("LC_SEALED_DIR", str(sealed))
    monkeypatch.setenv("GH_TOKEN", "not-a-real-token")
    # The pre-flight's lookup searches no folder that holds a real rex, so the build's does not either.
    real_rex = tmp_path / "rex-home"
    install_executable(real_rex, "rex", FAKE_CLAUDE_KIT)
    monkeypatch.setenv("PATH", os.pathsep.join([str(kit.parent), str(sealed), str(real_rex), "/usr/bin", "/bin"]))
    config = fake(tmp_path, "canary", plugin_dir=source, command=("claude-kit", "addy"))
    launcher._build(SPEC, config, launcher._protection(SPEC.id))
    seen = json.loads(record.read_text())
    assert seen["PATH"].split(os.pathsep) == [str(kit.parent), "/usr/bin", "/bin"]
    assert "GH_TOKEN" not in seen["names"] and "LC_SEALED_DIR" not in seen["names"]


def test_the_builds_kit_lookup_runs_with_path_unset(tmp_path, plugin_source, monkeypatch):
    source, commits = plugin_source
    record = tmp_path / "kit-env.json"
    kit = recording_kit(tmp_path, record)
    monkeypatch.delenv("PATH")
    config = fake(tmp_path, "canary", plugin_dir=source, command=(str(kit), "addy"))
    launcher._build(SPEC, config, launcher._protection(SPEC.id))
    assert json.loads(record.read_text())["PATH"] == os.defpath


# ---- the run's config dir and what shaped the run --------------------------


def test_the_run_config_dir_is_the_kits_or_the_default(tmp_path, monkeypatch, hermetic_shell):
    kit = kits(tmp_path, monkeypatch, "addy ~/.claude-addy")
    env = {**os.environ}
    failures = []
    assert launcher.run_config_dir(LaunchConfig(tmp_path, command=(str(kit), "addy")), env, launcher.protection(), failures) == (
        hermetic_shell / ".claude-addy").resolve()
    assert launcher.run_config_dir(LaunchConfig(tmp_path, command=("claude",)), env, launcher.protection(), failures) == (
        hermetic_shell / ".claude").resolve()
    assert failures == []


def test_a_config_dir_linked_into_a_protected_folder_is_never_resolved(tmp_path, plugin_source, monkeypatch,
                                                                      hermetic_shell):
    source, commits = plugin_source
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    (sealed / "settings.json").write_text(json.dumps({"env": {"PATH": "/x"}}))
    (hermetic_shell / ".claude").symlink_to(sealed)
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    built = build_case_root(SPEC, tmp_path / "cases", source, commits[1], guard=launcher.protection())
    config = fake(tmp_path, "canary")
    failures = []
    env = dict(os.environ)
    with touched() as seen:
        config_dir = launcher.run_config_dir(config, env, launcher.protection(), failures)
    assert config_dir == hermetic_shell / ".claude"
    assert failures == [] and reached(seen, sealed) == []
    with touched() as seen:
        message = refused(built, config)
    assert reached(seen, sealed) == []
    assert f"{hermetic_shell / '.claude' / 'settings.json'} is covered by a pdlc protected entry" in message
    assert str(sealed) not in message


def test_a_config_dir_reached_through_a_linked_home_keeps_its_memory(tmp_path, plugin_source, monkeypatch):
    # HOME is a link to the folder above the work dir, so the config dir is that
    # folder's .claude by its link-free path, and its memory files are the user's.
    source, commits = plugin_source
    (tmp_path / ".claude").mkdir()
    (tmp_path / "home-link").symlink_to(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home-link"))
    result = run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=source))
    settings = json.loads((Path(result["case_root"]) / "product" / ".claude" / "settings.local.json").read_text())
    assert str(tmp_path / ".claude" / "CLAUDE.md") not in settings["claudeMdExcludes"]
    assert str(tmp_path / "CLAUDE.md") in settings["claudeMdExcludes"]
    assert result["ended"] == "success"


def test_a_config_dir_with_dot_dot_after_a_link_is_walked_as_the_kernel_reads_it(tmp_path, plugin_source,
                                                                                monkeypatch):
    # HOME is hl/../h, and hl links into the protected folder, so the kernel's ~/.claude is in there.
    source, commits = plugin_source
    sealed = tmp_path / "sealed"
    (sealed / "sub").mkdir(parents=True)
    (sealed / "h" / ".claude").mkdir(parents=True)
    (sealed / "h" / ".claude" / "settings.json").write_text(json.dumps({"env": {"PATH": "/x"}}))
    (tmp_path / "hl").symlink_to(sealed / "sub")
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    built = build_case_root(SPEC, tmp_path / "cases", source, commits[1], guard=launcher.protection())
    monkeypatch.setenv("HOME", f"{tmp_path}/hl/../h")
    with touched() as seen:
        message = refused(built, fake(tmp_path, "canary"))
    assert reached(seen, sealed) == []
    assert f"- {tmp_path}/hl/../h/.claude/settings.json is covered by a pdlc protected entry" in "\n".join(
        line.split(", so")[0] for line in message.splitlines())
    assert str(sealed) not in message


def test_preflight_expects_the_run_config_dirs_memory_to_load(tmp_path, plugin_source, monkeypatch):
    # With HOME above the case, ~/.claude is both an ancestor's .claude and the run's
    # config dir, so its CLAUDE.md is the user memory and must not be excluded.
    source, commits = plugin_source
    monkeypatch.setenv("HOME", str(tmp_path))
    unaware = build_case_root(SPEC, tmp_path / "cases", source, commits[1], guard=Protection())
    assert "differs from the settings pdlc-evals writes" in refused(unaware, fake(tmp_path, "canary"))
    aware = build_case_root(dataclasses.replace(SPEC, id="aware"), tmp_path / "cases", source, commits[1],
                            guard=Protection(), user_config_dir=(tmp_path / ".claude").resolve())
    assert run_coordinator(aware, fake(tmp_path, "canary"))["ended"] == "success"


@pytest.mark.parametrize(
    "command, kit",
    [
        (("claude-kit", "addy"), "addy"),
        (("/opt/kit/claude-kit", "work", "--verbose"), "work"),
        (("env", "A=1", "claude-kit", "main"), "main"),
        (("claude-kit",), None),
        (("claude",), None),
    ],
)
def test_kit_name(command, kit):
    assert launcher.kit_name(command, {"PATH": ""}, launcher.Protection()) == kit


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_the_result_records_what_shaped_the_run(case, tmp_path, hermetic_shell):
    user = hermetic_shell / ".claude"
    user.mkdir()
    (user / "CLAUDE.md").write_text("User memory. @extra.md\n")
    (user / "extra.md").write_text("Imported.\n")
    (user / "settings.json").write_text("{}\n")
    (case.product / "CLAUDE.md").write_text("Project memory.\n")
    result = run_coordinator(case, fake(tmp_path, "restart-good"))
    assert (result["model"], result["answer_models"]) == ("claude-opus-5-6", ["claude-opus-5-6"])
    assert result["kit"] is None
    assert result["plugin_commit"] == case.plugin_commit
    shas = result["loaded_files_sha256"]
    for path in (user / "CLAUDE.md", user / "extra.md", user / "settings.json", case.product / "CLAUDE.md",
                 case.sandbox_settings):
        assert shas[str(path.resolve())] == sha256(path)


def test_a_trial_with_a_kit_records_the_kits_files_and_not_the_users(case, tmp_path, monkeypatch, hermetic_shell):
    kit = tmp_path / "kit"
    for folder in (hermetic_shell / ".claude", kit):
        folder.mkdir()
        (folder / "CLAUDE.md").write_text(f"Memory in {folder.name}.\n")
    monkeypatch.setattr(launcher, "_kits", lambda *_: [launcher.Kit("made-up-kit", kit, ())])
    shas = run_coordinator(case, fake(tmp_path, "restart-good"))["loaded_files_sha256"]
    memory = {path: sha for path, sha in shas.items() if path.endswith("CLAUDE.md")}
    assert memory == {str(kit / "CLAUDE.md"): sha256(kit / "CLAUDE.md")}


# ---- tool calls outside the case root ---------------------------------------


def test_tool_calls_outside_the_case_root_are_flagged_not_failed(case, tmp_path, hermetic_shell):
    result = run_coordinator(case, fake(tmp_path, "wanderer"))
    assert result["ended"] == "success"
    assert [(f["tool"], f["input"], f["path"]) for f in result["outside_case_root"]] == [
        ("Read", "file_path", str(hermetic_shell / "notes.md")),
        ("Glob", "pattern", "/etc/*.conf"),
        ("Glob", "path", "../.."),
    ]
    assert all(f["tool_use_id"].startswith("toolu_") for f in result["outside_case_root"])


def test_outside_case_root_reads_only_the_agents_own_events(tmp_path):
    block = {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/etc/hosts"}}
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps({"type": kind, "message": {"content": [block]}}) + "\n" for kind in ("user", "assistant")))
    assert len(launcher.outside_case_root(path, tmp_path, tmp_path, "/home")) == 1


def test_outside_case_root_reads_every_path_input(tmp_path):
    root, home = Path("/w/case"), "/home/u"
    calls_in = [
        ("Read", {"file_path": "/w/case"}),
        ("Read", {"file_path": "/w/case/product/a.md"}),
        ("Edit", {"file_path": "notes.md"}),
        ("Grep", {"pattern": "/etc/x", "path": "../profile"}),
        ("Glob", {"pattern": "**/*.md"}),
        ("Glob", {"pattern": "../../x", "path": "a/b"}),
        ("Read", {"file_path": 7}),
        ("Bash", {"command": "cat /etc/hosts"}),
    ]
    calls_out = [
        ("Read", {"file_path": "/w/case2/a.md"}),
        ("NotebookEdit", {"notebook_path": "~/n.ipynb"}),
        ("Grep", {"pattern": "x", "path": "/w"}),
        ("Glob", {"pattern": "../../*"}),
        ("Glob", {"pattern": "*.md", "path": "/tmp"}),
    ]
    lines = ["not json", json.dumps({"type": "user", "message": {"content": "text"}})]
    for number, (name, tool_input) in enumerate(calls_in + calls_out):
        content = [{"type": "text", "text": "hi"}, {"type": "tool_use", "id": f"t{number}", "name": name, "input": tool_input}]
        lines.append(json.dumps({"type": "assistant", "message": {"content": content}}))
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(lines) + "\n")
    flags = launcher.outside_case_root(path, root, root / "product", home)
    assert [(f["tool_use_id"], f["tool"], f["input"], f["path"]) for f in flags] == [
        ("t8", "Read", "file_path", "/w/case2/a.md"),
        ("t9", "NotebookEdit", "notebook_path", "~/n.ipynb"),
        ("t10", "Grep", "path", "/w"),
        ("t11", "Glob", "pattern", "../../*"),
        ("t12", "Glob", "path", "/tmp"),
    ]


# ---- settings env blocks ------------------------------------------------------


CASE_NAMES = ["PATH", "SHELL", "CLAUDE_BIN", "CLAUDE_ENV_FILE", "GIT_SSH_COMMAND", "GIT_CONFIG_GLOBAL",
              "PDLC_REGISTRY", "PDLC_HOME", "GH_CONFIG_DIR", "TMPDIR"]


@pytest.mark.parametrize("name", CASE_NAMES)
def test_preflight_refuses_a_user_settings_env_that_overrides_the_case(case, tmp_path, hermetic_shell, name):
    settings = hermetic_shell / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"env": {name: "value-never-shown", "DISABLE_AUTO_COMPACT": "1"}}))
    message = refused(case, fake(tmp_path, "canary"))
    assert f"{settings.resolve()} sets {name} in env, which would override the case environment" in message
    assert "value-never-shown" not in message and "DISABLE_AUTO_COMPACT" not in message


def test_preflight_refuses_a_managed_or_project_env_that_overrides_the_case(case, tmp_path, monkeypatch):
    system = tmp_path / "managed"
    (system / "managed-settings.d").mkdir(parents=True)
    (system / "managed-settings.json").write_text(json.dumps({"env": {"PATH": "/x"}}))
    (system / "managed-settings.d" / "10-team.json").write_text(json.dumps({"env": {"GIT_SSH_COMMAND": "ssh"}}))
    (case.product / ".claude" / "settings.json").write_text(json.dumps({"env": {"PDLC_HOME": "/x"}}))
    monkeypatch.setattr(launcher.provenance, "SYSTEM_DIR", system)
    message = refused(case, fake(tmp_path, "canary"))
    assert f"{system / 'managed-settings.json'} sets PATH in env" in message
    assert f"{system / 'managed-settings.d' / '10-team.json'} sets GIT_SSH_COMMAND in env" in message
    assert f"{case.product / '.claude' / 'settings.json'} sets PDLC_HOME in env" in message


def test_preflight_refuses_a_cached_server_env_that_overrides_the_case(case, tmp_path, hermetic_shell):
    cached = hermetic_shell / ".claude" / "remote-settings.json"
    cached.parent.mkdir()
    cached.write_text(json.dumps({"env": {"PATH": "/x"}}))
    assert f"{cached.resolve()} sets PATH in env" in refused(case, fake(tmp_path, "canary"))


@pytest.mark.parametrize("per_user", [False, True])
def test_preflight_refuses_a_managed_preferences_env_that_overrides_the_case(case, tmp_path, monkeypatch, per_user):
    preferences = tmp_path / "Managed Preferences"
    folder = preferences / pwd.getpwuid(os.getuid()).pw_name if per_user else preferences
    folder.mkdir(parents=True)
    (folder / "com.anthropic.claudecode.plist").write_bytes(plistlib.dumps({"env": {"PATH": "/x"}}, fmt=plistlib.FMT_BINARY))
    monkeypatch.setattr(launcher.provenance, "MANAGED_PREFERENCES", preferences)
    assert f"{folder / 'com.anthropic.claudecode.plist'} sets PATH in env" in refused(case, fake(tmp_path, "canary"))


def test_preflight_refuses_a_settings_file_it_may_not_open(case, tmp_path, monkeypatch, hermetic_shell):
    settings = hermetic_shell / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{}")
    protect(tmp_path, monkeypatch, 'variable = "USER_CONFIG"')
    monkeypatch.setenv("USER_CONFIG", str(settings.parent.resolve()))
    message = refused(case, fake(tmp_path, "canary"))
    assert "$USER_CONFIG/settings.json is covered by a pdlc protected entry, so its env names cannot be checked" in message


def test_a_settings_file_under_a_linked_folder_is_never_opened(case, tmp_path, monkeypatch, hermetic_shell):
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    (sealed / "settings.json").write_text(json.dumps({"env": {"PATH": "/x"}}))
    linked = hermetic_shell / ".claude"
    linked.symlink_to(sealed)
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    failures = []
    with touched() as seen:
        launcher._check_settings_env(case, linked, launcher.protection(), failures)
    assert f"{linked / 'settings.json'} is covered by a pdlc protected entry, so its env names cannot be checked" in failures
    assert not [f for f in failures if "sets PATH" in f]
    assert seen and reached(seen, sealed) == []


def test_a_covered_settings_file_under_a_variable_folder_is_named_by_the_variable(case, tmp_path, monkeypatch):
    sealed = tmp_path / "sealed"
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    failures = []
    launcher._check_settings_env(case, sealed, launcher.protection(), failures)
    assert "$SEALED_DIR/settings.json is covered by a pdlc protected entry, so its env names cannot be checked" in failures
    assert failures and not [f for f in failures if str(sealed) in f]


def test_the_env_check_refuses_a_link_swapped_in_after_the_walk(tmp_path):
    target = tmp_path / "target.json"
    target.write_text(json.dumps({"env": {"PATH": "/x"}}))
    (tmp_path / "settings.json").symlink_to(target)
    failures = []
    assert launcher._env_names(tmp_path / "settings.json", tmp_path / "settings.json", failures) == []
    assert len(failures) == 1 and failures[0].startswith(f"cannot read {tmp_path / 'settings.json'} to check its env names:")


def test_the_env_check_opens_each_settings_file_by_its_link_free_path(case, tmp_path, hermetic_shell):
    real_config = tmp_path / "real-config"
    real_config.mkdir()
    (real_config / "settings.json").write_text(json.dumps({"env": {"PATH": "/x"}}))
    linked = hermetic_shell / ".claude"
    linked.symlink_to(real_config)
    failures = []
    with touched() as seen:
        launcher._check_settings_env(case, linked, launcher.Protection(), failures)
    assert f"{linked / 'settings.json'} sets PATH in env, which would override the case environment" in failures
    opened = [path for name, path in seen if name == "open"]
    assert str(real_config / "settings.json") in opened and str(linked / "settings.json") not in opened


def test_preflight_passes_env_names_the_case_does_not_set(case, tmp_path, hermetic_shell):
    settings = hermetic_shell / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"env": {"DISABLE_AUTO_COMPACT": "1"}}))
    assert run_coordinator(case, fake(tmp_path, "canary"))["ended"] == "success"


@pytest.mark.parametrize("text, expected", [("{not json", "cannot read"), ('{"env": ["PATH"]}', "env is not an object")])
def test_preflight_refuses_settings_whose_env_it_cannot_check(case, tmp_path, hermetic_shell, text, expected):
    settings = hermetic_shell / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(text)
    message = refused(case, fake(tmp_path, "canary"))
    assert f"{settings.resolve()}" in message and expected in message


def test_the_result_never_hashes_a_protected_file(case, tmp_path, monkeypatch, hermetic_shell):
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    (sealed / "secret.md").write_text("never read\n")
    user = hermetic_shell / ".claude"
    user.mkdir()
    (user / "CLAUDE.md").write_text(f"@{sealed / 'secret.md'}\n")
    protect(tmp_path, monkeypatch, 'variable = "SEALED_DIR"')
    monkeypatch.setenv("SEALED_DIR", str(sealed))
    # The case was built before the entry existed, so give it the rule it now needs.
    settings = json.loads(case.sandbox_settings.read_text())
    settings["permissions"]["deny"].insert(0, f"Read(/{sealed}/**)")
    case.sandbox_settings.write_text(json.dumps(settings))
    result = run_coordinator(case, fake(tmp_path, "canary"))
    assert result["loaded_files_sha256"]["$SEALED_DIR/secret.md"] == "skipped: protected"
    assert not [key for key in result["loaded_files_sha256"] if str(sealed).lower() in key.lower()]


# ---- the init event's safety fields -------------------------------------------


def test_the_result_records_the_init_events_safety_fields(case, tmp_path):
    result = run_coordinator(case, fake(tmp_path, "restart-good"))
    assert result["init"] == {
        "claude_code_version": "0.0.0-fake", "permissionMode": "dontAsk", "tools": ["Bash", "Read"],
        "mcp_servers": [], "plugins": [{"name": "pdlc", "path": str(case.plugin)}],
    }
    assert result["init_flags"] == []


def test_the_result_flags_an_init_event_that_did_not_take(case, tmp_path):
    result = run_coordinator(case, fake(tmp_path, "wrong-mode"))
    assert result["init"]["permissionMode"] == "default"
    assert result["init_flags"] == ["permissionMode is 'default', not dontAsk"]


def good_init(case):
    return {"claude_code_version": "9.9.9", "permissionMode": "dontAsk", "tools": [], "mcp_servers": [],
            "plugins": [{"name": "other", "path": "/x"}, {"name": "pdlc", "path": str(case.plugin)}]}


@pytest.mark.parametrize(
    "change, flag",
    [
        ({"permissionMode": "acceptEdits"}, "permissionMode is 'acceptEdits', not dontAsk"),
        ({"mcp_servers": [{"name": "files", "status": "connected"}]}, "MCP servers are loaded: files"),
        ({"plugins": [{"name": "pdlc", "path": "/elsewhere/pdlc"}]}, "the pdlc plugin loaded from /elsewhere/pdlc"),
        ({"plugins": [{"name": "other", "path": "/x"}]}, "the pdlc plugin did not load"),
        ({"plugins": None}, "the pdlc plugin did not load"),
    ],
)
def test_init_flags_name_each_safety_field_that_did_not_take(case, change, flag):
    init = {**good_init(case), **change}
    assert launcher.init_flags(init, case) == [flag]


def test_init_flags_judge_the_plugin_path_by_its_text(case, tmp_path):
    # The path comes from the transcript, so it is never resolved, which would stat it.
    link = tmp_path / "linked-plugin"
    link.symlink_to(case.plugin)
    for path, flags in ((f"{case.plugin}/.", []), (str(link), [f"the pdlc plugin loaded from {link}"])):
        init = {**good_init(case), "plugins": [{"name": "pdlc", "path": path}]}
        assert launcher.init_flags(init, case) == flags


def test_init_flags_without_an_init_event(case):
    assert launcher.init_flags(None, case) == ["no system/init event"]
    assert launcher.init_flags(good_init(case), case) == []
