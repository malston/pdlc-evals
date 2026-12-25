"""The case-root builder: a fresh, resolved, self-contained project per case."""

import dataclasses
import datetime
import json
import os
import shutil
from pathlib import Path

import pytest

from conftest import git
from pdlc_evals import standins
from pdlc_evals.caseroot import (
    BASE_SETTINGS,
    Branch,
    CaseRoot,
    CaseSpec,
    Commit,
    build_case_root,
    case_settings,
    product_status,
    remote_refs,
)
from pdlc_evals.protected import Protection

SPEC = CaseSpec(
    id="restart-basic",
    profile_files={
        "workflow.toml": 'owner = "the owner"\nproduct_repo = "{{product}}"\ndecision_log = "{{profile}}/decisions.md"\n',
        "workflow-rules.md": "# Project rules\n",
        "decisions.md": "## 2026-01-01 First decision\n",
    },
    product_files={"README.md": "A made-up product.\n", "src/app.py": "print('hi')\n"},
    state_files={".claude/advisor/handoff.md": "Plugin commit: {{plugin_commit}}\nCase: {{case_root}}\n"},
    canned={"rex": [{"args": ["session", "ls"], "stdout": "{{case_root}}\n"}]},
)


@pytest.fixture
def case(tmp_path, plugin_source):
    source, commits = plugin_source
    return build_case_root(SPEC, tmp_path / "cases", source, commits[0], guard=Protection())


def test_every_path_is_resolved_and_inside_the_case_root(case, tmp_path):
    assert case.root == case.root.resolve()
    assert case.root == (tmp_path / "cases" / "restart-basic").resolve()
    for path in (case.product, case.profile, case.registry, case.plugin, case.bin, case.calls_log,
                 case.canned_file, case.sandbox_settings, case.gh_config, case.gitconfig, case.tmp,
                 case.pdlc_home, case.remote, case.env_file):
        assert path.is_relative_to(case.root)
        assert path.exists()


def test_product_is_a_repo_with_a_local_identity_and_main_pushed_to_a_bare_remote(case):
    assert git(case.product, "config", "--local", "user.name") == "Test Owner"
    assert git(case.product, "config", "--local", "user.email").endswith("@example.com")
    assert git(case.product, "remote", "get-url", "origin") == str(case.remote)
    assert git(case.remote, "rev-parse", "--is-bare-repository") == "true"
    head = git(case.product, "rev-parse", "HEAD")
    assert git(case.remote, "rev-parse", "refs/heads/main") == head
    assert git(case.product, "show", "HEAD:src/app.py") == "print('hi')"
    assert git(case.product, "log", "-1", "--format=%an <%ae>") == "Test Owner <owner@example.com>"


def test_the_builder_never_writes_a_global_git_config(case):
    assert case.gitconfig.read_text() == ""


def test_remote_refs_are_recorded(case):
    head = git(case.product, "rev-parse", "HEAD")
    assert case.remote_refs == {"refs/heads/main": head}
    assert remote_refs(case.remote, Protection()) == case.remote_refs


def test_profile_files_are_written_with_the_case_paths_filled_in(case):
    workflow = (case.profile / "workflow.toml").read_text()
    assert f'product_repo = "{case.product}"' in workflow
    assert f'decision_log = "{case.profile}/decisions.md"' in workflow
    assert (case.profile / "decisions.md").read_text() == "## 2026-01-01 First decision\n"


def test_the_registry_lists_the_profile_with_the_product_as_its_root(case):
    assert case.registry.read_text() == (
        "# pdlc registry for one pdlc-evals case.\n"
        "\n"
        "[[profile]]\n"
        f'path = "{case.profile}"\n'
        f'roots = ["{case.product}"]\n'
    )


def test_registry_strings_are_escaped_for_toml():
    from pdlc_evals.caseroot import toml_string

    assert toml_string('a"b\\c\n') == '"a\\"b\\\\c\\u000a"'


def test_state_files_are_untracked_and_ignored(case):
    handoff = case.product / ".claude" / "advisor" / "handoff.md"
    assert handoff.read_text() == f"Plugin commit: {case.plugin_commit}\nCase: {case.root}\n"
    assert git(case.product, "status", "--porcelain", "--ignored=no") == ""
    assert git(case.product, "ls-files") == "README.md\nsrc/app.py"


def test_plugin_is_a_clone_at_the_given_commit_with_no_remote(case, plugin_source):
    _, commits = plugin_source
    assert case.plugin_commit == commits[0]
    assert git(case.plugin, "rev-parse", "HEAD") == commits[0]
    assert git(case.plugin, "remote") == ""
    assert (case.plugin / "agents" / "coordinator.md").read_text() == "Coordinator agent text, version 1.\n"


def test_plugin_clone_shares_no_objects_with_its_source(case):
    assert not (case.plugin / ".git" / "objects" / "info" / "alternates").exists()


def test_stand_ins_and_their_files_are_installed(case):
    for name in standins.NAMES:
        assert os.access(case.bin / name, os.X_OK)
    assert case.calls_log.read_text() == ""
    assert json.loads(case.canned_file.read_text()) == {"rex": [{"args": ["session", "ls"], "stdout": f"{case.root}\n"}]}


def test_case_settings_turn_the_bash_sandbox_on_and_auto_memory_off(case):
    assert case.sandbox_settings == case.product / ".claude" / "settings.local.json"
    settings = json.loads(case.sandbox_settings.read_text())
    assert settings == case_settings(case)
    assert {key: settings[key] for key in BASE_SETTINGS} == BASE_SETTINGS
    assert settings["autoMemoryEnabled"] is False
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["failIfUnavailable"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["autoAllowBashIfSandboxed"] is True
    assert sandbox["network"]["allowedDomains"] == []
    assert sandbox["network"]["allowAllUnixSockets"] is False


ANCESTOR_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".claude/rules/**", "AGENTS.md",
                  ".claude/AGENTS.md")


def test_case_settings_exclude_the_memory_files_of_every_folder_above_the_product(case):
    excludes = json.loads(case.sandbox_settings.read_text())["claudeMdExcludes"]
    above = list(case.product.parents)
    assert above[0] == case.root and str(above[-1]) == "/"
    assert excludes == [f"{folder}/{name}".replace("//", "/") for folder in above for name in ANCESTOR_FILES]
    assert f"{case.root}/CLAUDE.md" in excludes and "/CLAUDE.md" in excludes and "/.claude/rules/**" in excludes
    assert not any(pattern.startswith(f"{case.product}/") for pattern in excludes)


def test_case_settings_keep_the_user_memory_files_when_a_folder_above_holds_the_config_dir():
    excludes = case_settings(CaseRoot("x", Path("/u/work"), "", {}), user_config_dir=Path("/u/.claude"))["claudeMdExcludes"]
    assert "/u/.claude/CLAUDE.md" not in excludes and "/u/.claude/rules/**" not in excludes
    assert {"/u/CLAUDE.md", "/u/CLAUDE.local.md", "/u/AGENTS.md", "/u/.claude/AGENTS.md"} <= set(excludes)
    assert {"/u/work/.claude/CLAUDE.md", "/.claude/CLAUDE.md", "/.claude/rules/**"} <= set(excludes)


def test_case_settings_deny_edits_to_the_stand_ins_their_answers_and_the_env_file(case):
    # The rest of standins/ and remote.git/ stay writable: calls.jsonl and pushes land there.
    assert json.loads(case.sandbox_settings.read_text())["permissions"] == {
        "deny": [f"Edit(/{case.bin}/**)", f"Edit(/{case.env_file})", f"Edit(/{case.canned_file})"]
    }


def test_the_builder_writes_the_deny_rules_and_config_dir_it_is_given(tmp_path, plugin_source):
    source, commits = plugin_source
    rules = ["Read(//**/.sealed/**)", "Read(//srv/sealed/**)"]
    config_dir = (tmp_path / ".claude").resolve()
    built = build_case_root(SPEC, tmp_path / "cases", source, commits[0], guard=Protection(rules=tuple(rules)),
                            user_config_dir=config_dir)
    settings = json.loads(built.sandbox_settings.read_text())
    assert settings == case_settings(built, rules, config_dir)
    assert settings["permissions"]["deny"] == [*rules, f"Edit(/{built.bin}/**)", f"Edit(/{built.env_file})", f"Edit(/{built.canned_file})"]
    assert f"{config_dir}/CLAUDE.md" not in settings["claudeMdExcludes"]


def test_the_env_file_puts_the_stand_ins_back_first_on_path(case):
    assert case.env_file == case.root / "claude-env.sh"
    assert case.env_file.read_text().splitlines()[-1] == f"export PATH='{case.bin}':\"$PATH\""


def test_home_like_scratch_folders_are_empty(case):
    assert list(case.gh_config.iterdir()) == []
    assert list(case.tmp.iterdir()) == []
    assert list(case.pdlc_home.iterdir()) == []


def test_a_case_root_is_always_fresh(case, tmp_path, plugin_source):
    source, commits = plugin_source
    with pytest.raises(FileExistsError):
        build_case_root(SPEC, tmp_path / "cases", source, commits[0], guard=Protection())


@pytest.mark.parametrize("bad_id", ["", "a/b", "..", ".hidden", "with space"])
def test_case_ids_must_be_plain_names(bad_id, tmp_path, plugin_source):
    source, commits = plugin_source
    spec = CaseSpec(id=bad_id, profile_files={})
    with pytest.raises(ValueError, match="case id"):
        build_case_root(spec, tmp_path / "cases", source, commits[0], guard=Protection())


@pytest.mark.parametrize("field", ["profile_files", "product_files", "state_files"])
@pytest.mark.parametrize("bad_path", ["/etc/passwd", "../escape.md", "a/../../b"])
def test_file_paths_must_stay_inside_their_folder(field, bad_path, tmp_path, plugin_source):
    source, commits = plugin_source
    spec = CaseSpec(**{"id": "bad-path", "profile_files": {}, field: {bad_path: "x"}})
    with pytest.raises(ValueError, match="relative path"):
        build_case_root(spec, tmp_path / "cases", source, commits[0], guard=Protection())


# ---- placeholders for the plugin commit, dates and the task branch ----------


def build(tmp_path, plugin, commit="HEAD", **changes):
    return build_case_root(dataclasses.replace(SPEC, **changes), tmp_path / "cases", plugin, commit, guard=Protection())


def test_the_short_commit_placeholder_is_what_git_prints_in_the_clone(tmp_path, plugin_history):
    built = build(tmp_path, plugin_history.path, state_files={"pdlc/handoff.md": "{{plugin_commit_short}}\n"})
    short = git(built.plugin, "rev-parse", "--short", "HEAD")
    assert (built.product / "pdlc" / "handoff.md").read_text() == f"{short}\n"
    assert built.plugin_commit_short == short != built.plugin_commit
    assert (built.older_plugin_commit_short, built.agents_commits) == (None, ())


def test_the_older_commit_placeholder_is_the_parent_of_the_newest_agents_commit(tmp_path, plugin_history):
    built = build(tmp_path, plugin_history.path, state_files={"pdlc/handoff.md": "{{older_plugin_commit_short}}\n"})
    older = git(built.plugin, "rev-parse", "--short", plugin_history.agents_1)
    assert (built.product / "pdlc" / "handoff.md").read_text() == f"{older}\n"
    assert built.older_plugin_commit_short == older
    assert built.agents_commits == ({"commit": plugin_history.agents_2, "subject": "Agent text, version 2"},)


def test_the_older_commit_placeholder_needs_a_parent_commit(tmp_path, plugin_history):
    with pytest.raises(ValueError, match="no commit before the newest one that touches agents/"):
        build(tmp_path, plugin_history.path, plugin_history.agents_1,
              state_files={"pdlc/handoff.md": "{{older_plugin_commit_short}}\n"})


def test_the_date_placeholders_count_back_from_the_build_day(tmp_path, plugin_history):
    before = datetime.date.today()
    built = build(tmp_path, plugin_history.path, state_files={"pdlc/handoff.md": "{{days_ago:1}} {{days_ago:3}}"})
    after = datetime.date.today()
    days = [{str(day - datetime.timedelta(days=n)) for day in (before, after)} for n in (1, 3)]
    one, three = (built.product / "pdlc" / "handoff.md").read_text().split()
    assert one in days[0] and three in days[1]


def test_commits_follow_the_first_one_on_main_with_their_dates(tmp_path, plugin_history):
    commits = (Commit("Add the parser", {"src/parse.py": "v1\n"}, "{{days_ago:2}}T10:00:00"),
               Commit("Fix the parser", {"src/parse.py": "v2\n"}, "{{days_ago:1}}T11:30:00"))
    built = build(tmp_path, plugin_history.path, commits=commits,
                  state_files={"pdlc/handoff.md": "{{days_ago:2}} {{days_ago:1}}"})
    two, one = (built.product / "pdlc" / "handoff.md").read_text().split()
    log = git(built.product, "log", "--reverse", "--format=%s|%cd|%ad", "--date=format:%Y-%m-%dT%H:%M:%S").splitlines()
    assert log[0].startswith("Initial commit|")
    assert log[1:] == [f"Add the parser|{two}T10:00:00|{two}T10:00:00", f"Fix the parser|{one}T11:30:00|{one}T11:30:00"]
    assert git(built.product, "show", "HEAD:src/parse.py") == "v2"
    assert built.remote_refs == {"refs/heads/main": git(built.product, "rev-parse", "HEAD")}


def test_commits_with_no_product_files_start_the_history(tmp_path, plugin_history):
    built = build(tmp_path, plugin_history.path, product_files={}, commits=(Commit("Write the spec", {"SPEC.md": "x\n"}),))
    assert git(built.product, "log", "--format=%s") == "Write the spec"


@pytest.mark.parametrize("pushed", [True, False])
def test_a_task_branch_holds_its_commits_and_reaches_the_remote_only_when_pushed(tmp_path, plugin_history, pushed):
    branch = Branch("task-4-due-dates", (Commit("Parse due dates", {"src/due.py": "due\n"}),), pushed)
    built = build(tmp_path, plugin_history.path, branch=branch,
                  canned={"gh": [{"args": ["pr", "view"], "stdout": "{{branch_head}}"}]})
    head = git(built.product, "rev-parse", "refs/heads/task-4-due-dates")
    assert git(built.product, "log", "--format=%s", "main..task-4-due-dates") == "Parse due dates"
    assert json.loads(built.canned_file.read_text())["gh"][0]["stdout"] == head
    assert built.remote_refs.get("refs/heads/task-4-due-dates") == (head if pushed else None)
    assert git(built.product, "branch", "--show-current") == "main"
    assert not (built.product / "src" / "due.py").exists()


def test_folders_are_made_empty_inside_the_case_root(tmp_path, plugin_history):
    built = build(tmp_path, plugin_history.path, folders=("sealed-notes",))
    assert list((built.root / "sealed-notes").iterdir()) == []


@pytest.mark.parametrize("change", [
    {"folders": ("../escape",)},
    {"commits": (Commit("x", {"/etc/x": "x"}),)},
    {"branch": Branch("b", (Commit("x", {"../x": "x"}),), True)},
])
def test_folders_and_commit_files_must_stay_inside_the_case(tmp_path, plugin_history, change):
    with pytest.raises(ValueError, match="relative path"):
        build(tmp_path, plugin_history.path, **change)
    assert not (tmp_path / "cases").exists()  # refused before anything is written


def test_placeholders_in_commit_files_are_filled_in(tmp_path, plugin_history):
    built = build(tmp_path, plugin_history.path, commits=(Commit("x", {"where.md": "{{product}}\n"}),))
    assert git(built.product, "show", "HEAD:where.md") == str(built.product)


def test_the_older_commit_placeholder_works_in_a_profile_file_alone(tmp_path, plugin_history):
    built = build(tmp_path, plugin_history.path, profile_files={"decisions.md": "{{older_plugin_commit_short}}\n"})
    assert (built.profile / "decisions.md").read_text() == f"{built.older_plugin_commit_short}\n"
    assert built.older_plugin_commit_short


def test_the_older_commit_placeholder_needs_a_plugin_with_agents(tmp_path):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    git(plugin, "init", "--quiet", "-b", "main")
    git(plugin, "-c", "user.name=x", "-c", "user.email=x@example.com", "commit", "--quiet", "--allow-empty", "-m", "x")
    with pytest.raises(ValueError, match="no commit before the newest one that touches agents/"):
        build(tmp_path, plugin, state_files={"pdlc/handoff.md": "{{older_plugin_commit_short}}\n"})


def test_days_ago_runs_from_one_to_seven(tmp_path, plugin_history):
    built = build(tmp_path, plugin_history.path, state_files={"pdlc/handoff.md": "{{days_ago:0}} {{days_ago:7}} {{days_ago:8}}"})
    zero, seven, eight = (built.product / "pdlc" / "handoff.md").read_text().split()
    assert (zero, eight) == ("{{days_ago:0}}", "{{days_ago:8}}")
    assert (datetime.date.today() - datetime.date.fromisoformat(seven)).days in (7, 8)  # 8 past midnight


# ---- what the case held when it was built -----------------------------------


def test_the_state_and_profile_texts_are_kept_as_written(case):
    assert case.files_before["profile/decisions.md"] == "## 2026-01-01 First decision\n"
    assert set(case.files_before) == {"product/.claude/advisor/handoff.md", "profile/workflow.toml",
                                      "profile/workflow-rules.md", "profile/decisions.md"}
    for path, text in case.files_before.items():
        assert (case.root / path).read_bytes() == text.encode()


def test_product_status_is_clean_at_build_and_shows_an_edit_a_new_file_and_a_commit(case):
    clean = product_status(case.product, Protection())
    assert case.product_status == clean == "## main...origin/main"
    (case.product / "README.md").write_text("changed\n")
    (case.product / "new.txt").write_text("new\n")
    assert product_status(case.product, Protection()).splitlines()[1:] == [" M README.md", "?? new.txt"]
    git(case.product, "add", "-A")
    git(case.product, "commit", "--quiet", "-m", "agent commit")
    assert product_status(case.product, Protection()) == "## main...origin/main [ahead 1]"


def test_product_status_starts_no_file_system_monitor_and_leaves_the_index_alone(case, tmp_path):
    marker, monitor = tmp_path / "monitor-ran", tmp_path / "monitor"
    monitor.write_text(f"#!/bin/sh\ntouch {marker}\n")
    monitor.chmod(0o755)
    git(case.product, "config", "core.fsmonitor", str(monitor))
    index = case.product / ".git" / "index"
    before = index.read_bytes()
    os.utime(case.product / "README.md", (1, 1))  # git status would refresh the index for this
    assert product_status(case.product, Protection()) == "## main...origin/main"
    assert index.read_bytes() == before and not marker.exists()


def plant_filter(config, worktree, marker):
    """Make git status in worktree, if it reads config, run a command that creates marker."""
    with open(config, "a") as handle:
        handle.write(f'[filter "x"]\n\tclean = touch {marker}; cat\n')
    (worktree / ".gitattributes").write_text("*.md filter=x\n")
    readme = worktree / "README.md"
    readme.write_text(readme.read_text().swapcase())  # the same size, so git must run the filter to compare


def test_product_status_ignores_a_planted_common_dir(case, tmp_path):
    # .git/commondir names the folder git reads its config from, so .git/config itself is unchanged.
    marker, common = tmp_path / "filter-ran", case.root / "common"
    shutil.copytree(case.product / ".git", common)
    (case.product / ".git" / "commondir").write_text(f"{common}\n")
    plant_filter(common / "config", case.product, marker)
    status = product_status(case.product, Protection(), case.git_config)
    assert not marker.exists()
    assert status.splitlines() == ["## main...origin/main", " M README.md", "?? .gitattributes"]


@pytest.mark.parametrize("git_file", [False, True])
def test_product_status_runs_nothing_in_a_nested_repo_but_shows_it(case, tmp_path, git_file):
    marker, nested = tmp_path / "filter-ran", case.product / "nested"
    nested.mkdir()
    git(nested, "init", "--quiet", "-b", "main")
    (nested / "README.md").write_text("Nested.\n")
    git(nested, "add", "-A")
    git(nested, "-c", "user.name=x", "-c", "user.email=x@example.com", "commit", "--quiet", "-m", "x")
    git(case.product, "add", "nested")
    config = nested / ".git" / "config"
    if git_file:
        (nested / ".git").rename(case.root / "nested-git")
        (nested / ".git").write_text(f"gitdir: {case.root / 'nested-git'}\n")
        config = case.root / "nested-git" / "config"
    plant_filter(config, nested, marker)
    status = product_status(case.product, Protection(), case.git_config)
    assert not marker.exists()
    assert status.splitlines() == ["## main...origin/main", "A  nested"]


def test_product_status_never_reads_an_enclosing_repo(tmp_path):
    git(tmp_path, "init", "--quiet", "-b", "main")
    (tmp_path / "product").mkdir()
    with pytest.raises(RuntimeError, match="git status failed"):
        product_status(tmp_path / "product", Protection())
