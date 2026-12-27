"""The folders that hold the answers, and the rules that keep a trial out of them."""

import json
from pathlib import Path

import pytest
from evalkit import FatalTaskError

from conftest import git, reached, touched
from pdlc_evals import answers
from pdlc_evals.launcher import LaunchConfig, run_coordinator
from pdlc_evals.protected import Protection
from test_launcher import SPEC, case, fake, record  # noqa: F401  (case is a fixture)

FOLDERS = ("cases", "evals", "runs", "src", "tests", "work", ".git")


def commit(repo):
    git(repo, "init", "--quiet", "-b", "main")
    git(repo, "-c", "user.name=Test Owner", "-c", "user.email=owner@example.com", "commit", "--quiet", "--allow-empty", "-m", "x")


@pytest.fixture
def clone(tmp_path):
    """A clone with one worktree: (clone, worktree)."""
    clone, tree = tmp_path / "clone", tmp_path / "tree"
    clone.mkdir()
    commit(clone)
    git(clone, "worktree", "add", "--quiet", "-b", "other", str(tree))
    return clone.resolve(), tree.resolve()


def rules(clones):
    return answers.deny_rules(answers.answer_folders(clones, Protection()))


def rules_for(*checkouts):
    return [f"Read(/{checkout}/{name}/**)" for checkout in checkouts for name in FOLDERS]


def test_every_answer_folder_of_a_clone_and_its_worktrees_gets_a_rule(clone):
    assert sorted(rules([clone[0]])) == sorted(rules_for(*clone))


def test_a_worktree_leads_to_its_clone_and_nothing_is_listed_twice(clone):
    assert sorted(rules([clone[1], clone[0]])) == sorted(rules_for(*clone))


def test_the_virtual_environment_gets_no_rule_since_the_stand_ins_run_its_python(clone):
    assert not [rule for rule in rules([clone[0]]) if ".venv" in rule]


def test_a_copy_of_this_repo_without_git_is_covered_alone(tmp_path):
    assert rules([tmp_path]) == rules_for(tmp_path.resolve())


@pytest.mark.parametrize("name", ["missing", "a (copy)"])
def test_a_clone_no_rule_can_name_is_an_error(tmp_path, name):
    if name != "missing":
        (tmp_path / name).mkdir()
    with pytest.raises(ValueError, match="missing|copy"):
        rules([tmp_path / name])


def test_a_trial_gets_the_rules_and_still_runs(tmp_path, plugin_source, clone):
    source, _ = plugin_source
    result = run_coordinator(SPEC, fake(tmp_path, "restart-good", plugin_dir=source, answer_clones=(clone[0],)))
    settings = json.loads((tmp_path / "work/cases/restart-basic/product/.claude/settings.local.json").read_text())
    assert set(rules_for(*clone)) <= set(settings["permissions"]["deny"])
    assert result["ended"] == "success"


def test_a_case_built_without_the_rules_is_refused(case, tmp_path, clone):  # noqa: F811
    with pytest.raises(FatalTaskError) as caught:
        run_coordinator(case, fake(tmp_path, "canary", answer_clones=(clone[0],)))
    assert f"lacks the deny rule Read(/{clone[0]}/cases/**)" in str(caught.value)
    assert record(case) is None


@pytest.mark.parametrize("which", [0, 1])
def test_a_work_folder_inside_an_answer_folder_is_refused_before_anything_is_built(tmp_path, plugin_source, clone, which):
    work = clone[which] / "work" / "one"
    with pytest.raises(FatalTaskError, match="PDLC_EVALS_WORK_DIR"):
        run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=plugin_source[0], work_dir=work, answer_clones=(clone[0],)))
    assert not work.exists()


def test_a_clone_that_cannot_be_read_stops_the_trial(tmp_path, plugin_source):
    with pytest.raises(FatalTaskError, match="missing"):
        run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=plugin_source[0], answer_clones=(tmp_path / "missing",)))


def test_a_real_run_hides_this_repo_and_the_other_clones(monkeypatch, tmp_path):
    monkeypatch.delenv("PDLC_EVALS_OTHER_CLONES", raising=False)
    assert LaunchConfig.from_env().answer_clones == (answers.REPO,)
    assert (answers.REPO / "cases" / "restart").is_dir()
    monkeypatch.setenv("PDLC_EVALS_OTHER_CLONES", f"{tmp_path}/a:~/b:")
    assert LaunchConfig.from_env().answer_clones == (answers.REPO, tmp_path / "a", Path.home() / "b")


def test_the_work_folders_of_earlier_runs_are_hidden_too(tmp_path, plugin_source):
    # They hold earlier transcripts, and sit beside this run's work folder, outside every clone.
    earlier = tmp_path / "all" / "run.1"
    (earlier / "transcripts").mkdir(parents=True)
    (tmp_path / "all" / "unrelated").mkdir()
    work = tmp_path / "all" / "run.2"
    (work / "transcripts").mkdir(parents=True)
    run_coordinator(SPEC, fake(tmp_path, "restart-good", plugin_dir=plugin_source[0], work_dir=work))
    settings = json.loads((work / "cases/restart-basic/product/.claude/settings.local.json").read_text())
    assert [rule for rule in settings["permissions"]["deny"] if rule.startswith("Read(")] == [f"Read(/{earlier.resolve()}/**)"]


def test_a_linked_earlier_run_is_hidden_where_it_leads(tmp_path):
    work, elsewhere = tmp_path / "all" / "run.2", tmp_path / "elsewhere"
    work.mkdir(parents=True)
    (elsewhere / "transcripts").mkdir(parents=True)
    (tmp_path / "all" / "run.1").symlink_to(elsewhere)
    assert answers.earlier_runs(work, Protection()) == [elsewhere]


def test_a_work_folder_with_nothing_beside_it_has_no_earlier_runs(tmp_path):
    assert answers.earlier_runs(tmp_path / "not-made-yet" / "run.1", Protection()) == []


# ---- the user's protected folders --------------------------------------------


@pytest.fixture
def sealed(tmp_path):
    """(a protected folder that looks like an earlier run and a clone, a link into it, the guard that covers it)."""
    folder = tmp_path / "all" / "sealed"
    (folder / "transcripts").mkdir(parents=True)
    (folder / ".git").mkdir()
    link = tmp_path / "all" / "link"
    link.symlink_to(folder)
    return folder, link, Protection(folders=((str(folder), "SEALED_DIR"),))


def test_a_protected_folder_beside_the_work_folder_is_never_touched(tmp_path, sealed):
    folder, _, guard = sealed
    with touched() as seen:
        found = answers.earlier_runs(tmp_path / "all" / "run.1", guard)
    assert found == [] and reached(seen, folder) == []


@pytest.mark.parametrize("which", [0, 1], ids=["itself", "a link into it"])
def test_a_protected_private_folder_is_never_touched(sealed, which):
    # Its own entry already denies it.
    with touched() as seen:
        found = answers.private_folders([sealed[which]], sealed[2])
    assert found == [] and reached(seen, sealed[0]) == []


@pytest.mark.parametrize("which", [0, 1], ids=["itself", "a link into it"])
def test_a_protected_clone_is_never_touched(sealed, which):
    with touched() as seen:
        found = answers.answer_folders([sealed[which]], sealed[2])
    assert found == [] and reached(seen, sealed[0]) == []


# ---- private folders ---------------------------------------------------------


def denied_reads(work):
    settings = json.loads((work / "cases/restart-basic/product/.claude/settings.local.json").read_text())
    return [rule for rule in settings["permissions"]["deny"] if rule.startswith("Read(")]


def test_a_trial_may_read_no_private_folder_and_still_runs(tmp_path, plugin_source):
    notes, real = tmp_path / "notes", tmp_path / "real"
    notes.mkdir()
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    config = fake(tmp_path, "restart-good", plugin_dir=plugin_source[0], private_folders=(notes, link))
    assert run_coordinator(SPEC, config)["ended"] == "success"
    # A link is denied where it leads, which is the path the sandbox sees.
    assert denied_reads(tmp_path / "work") == [f"Read(/{folder.resolve()}/**)" for folder in (notes, real)]


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_a_private_folder_that_is_not_a_folder_stops_the_trial(tmp_path, plugin_source, kind):
    path = tmp_path / kind
    if kind == "file":
        path.write_text("x")
    with pytest.raises(FatalTaskError, match="PDLC_EVALS_PRIVATE_FOLDERS"):
        run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=plugin_source[0], private_folders=(path,)))
    assert not (tmp_path / "work" / "cases").exists()


def test_a_work_folder_inside_a_private_folder_is_refused(tmp_path, plugin_source):
    with pytest.raises(FatalTaskError, match="PDLC_EVALS_WORK_DIR"):
        run_coordinator(SPEC, fake(tmp_path, "canary", plugin_dir=plugin_source[0], private_folders=(tmp_path,)))


def test_a_real_run_reads_the_private_folders_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("PDLC_EVALS_PRIVATE_FOLDERS", raising=False)
    assert LaunchConfig.from_env().private_folders == ()
    monkeypatch.setenv("PDLC_EVALS_PRIVATE_FOLDERS", f"{tmp_path}/a::~/b")
    assert LaunchConfig.from_env().private_folders == (tmp_path / "a", Path.home() / "b")
