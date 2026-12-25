"""Read deny rules for the user's pdlc protected folders, read from the registry and profiles only."""

import fnmatch
import os
import sys
import threading

import pytest

from pdlc_evals.protected import WITHHELD, Protection, ProtectedError, deny_rules, protection


def profile(folder, *entries):
    """A profile folder whose workflow.toml holds the given [[protected]] tables (as TOML text)."""
    folder.mkdir(parents=True)
    tables = "".join(f"\n[[protected]]\n{entry}\n" for entry in entries)
    (folder / "workflow.toml").write_text(f'owner = "the owner"\n{tables}')
    return folder


def registry(path, *profiles):
    path.write_text("".join(f'[[profile]]\npath = "{p}"\nroots = ["/nowhere"]\n\n' for p in profiles))
    return path


def env_for(reg, home, **extra):
    return {"PDLC_REGISTRY": str(reg), "HOME": str(home), **extra}


def test_no_registry_means_no_rules(tmp_path):
    assert deny_rules(env_for(tmp_path / "missing.toml", tmp_path)) == []


def test_the_default_registry_is_under_home(tmp_path):
    reg = tmp_path / ".config" / "pdlc" / "profiles.toml"
    reg.parent.mkdir(parents=True)
    registry(reg, profile(tmp_path / "p1", 'needle = ".sealed-notes"'))
    assert deny_rules({"HOME": str(tmp_path)}) == ["Read(//**/*.sealed-notes*)"]


def test_a_needle_with_no_slash_matches_any_name_that_contains_it(tmp_path):
    # The plugin's guard matches a needle as a substring, so a needle without
    # the leading dot must still cover the dotted folder.
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'needle = "acme-sealed"\nmessage = "Ask the owner."'))
    [rule] = deny_rules(env_for(reg, tmp_path))
    assert rule == "Read(//**/*acme-sealed*)"
    # fnmatch is this test's model of one path segment, not Claude Code's
    # matcher; the permissions docs quoted in protected.py are the authority.
    segment = rule[len("Read(//**/"):-1]
    for name in (".acme-sealed", "acme-sealed", "old-acme-sealed-notes", "acme-sealed.md"):
        assert fnmatch.fnmatchcase(name, segment)
    assert not fnmatch.fnmatchcase("acme-seal", segment)


def test_a_needle_that_is_a_relative_path_is_denied_at_any_depth(tmp_path):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'needle = "notes/sealed"'))
    assert deny_rules(env_for(reg, tmp_path)) == ["Read(//**/notes/sealed/**)"]


def test_a_needle_that_is_a_path_is_denied_at_that_path(tmp_path):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'needle = "/srv/sealed/"', 'needle = "~/sealed"'))
    assert deny_rules(env_for(reg, tmp_path / "home")) == ["Read(//srv/sealed/**)", f"Read(/{tmp_path}/home/sealed/**)"]


def test_a_variable_is_denied_at_the_folder_it_holds(tmp_path):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'variable = "SEALED_DIR"', 'variable = "OTHER_DIR"'))
    env = env_for(reg, tmp_path / "home", SEALED_DIR="/data/sealed/", OTHER_DIR="~/other")
    assert deny_rules(env) == ["Read(//data/sealed/**)", f"Read(/{tmp_path}/home/other/**)"]


def test_the_folders_are_never_opened(tmp_path):
    # A folder that does not exist still gets its rule: only the profile files are read.
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'variable = "SEALED_DIR"\nneedle = "gone"'))
    rules = deny_rules(env_for(reg, tmp_path, SEALED_DIR=str(tmp_path / "gone")))
    assert rules == ["Read(//**/*gone*)", f"Read(/{tmp_path}/gone/**)"]
    assert not (tmp_path / "gone").exists()


def test_rules_from_every_profile_are_kept_in_order_without_repeats(tmp_path):
    first = profile(tmp_path / "p1", 'needle = "alpha"', 'needle = "beta"')
    second = profile(tmp_path / "p2", 'needle = "beta"', 'needle = "gamma"')
    reg = registry(tmp_path / "r.toml", first, second)
    assert deny_rules(env_for(reg, tmp_path)) == [
        "Read(//**/*alpha*)", "Read(//**/*beta*)", "Read(//**/*gamma*)",
    ]


def test_a_profile_with_no_protected_entries_adds_nothing(tmp_path):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1"))
    assert deny_rules(env_for(reg, tmp_path)) == []


def test_a_profile_path_may_start_with_a_tilde(tmp_path):
    profile(tmp_path / "home" / "p1", 'needle = "alpha"')
    reg = tmp_path / "r.toml"
    reg.write_text('[[profile]]\npath = "~/p1"\nroots = ["/nowhere"]\n')
    assert deny_rules(env_for(reg, tmp_path / "home")) == ["Read(//**/*alpha*)"]


def broken(tmp_path, workflow_text):
    folder = tmp_path / "p1"
    folder.mkdir()
    (folder / "workflow.toml").write_text(workflow_text)
    return registry(tmp_path / "r.toml", folder)


@pytest.mark.parametrize(
    "workflow_text, expected",
    [
        ('[[protected]]\nmessage = "nothing to match"\n', "needs a needle or a variable"),
        ('[[protected]]\nneedle = "a"\nneedl = "b"\n', "unknown key 'needl'"),
        ('[[protected]]\nneedle = ""\n', "needle must be non-empty text"),
        ('[[protected]]\nneedle = 3\n', "needle must be non-empty text"),
        ('[[protected]]\nvariable = "1BAD"\n', "variable must be a shell variable name"),
        ('protected = "sealed"\n', "`protected` must be [[protected]] tables"),
        ('protected = ["sealed"]\n', "must be a [[protected]] table"),
        ('[[protected]\n', "cannot parse"),
        ('[[protected]]\nneedle = "notes*"\n', "cannot be written as a Read rule"),
        ('[[protected]]\nneedle = "!notes"\n', "cannot be written as a Read rule"),
        ('[[protected]]\nneedle = "a/../b"\n', "cannot be written as a Read rule"),
        ('[[protected]]\nneedle = "a/./b"\n', "cannot be written as a Read rule"),
        ('[[protected]]\nneedle = "./sealed"\n', "cannot be written as a Read rule"),
        ('[[protected]]\nneedle = "a)b"\n', "cannot be written as a Read rule"),
        ('[[protected]]\nneedle = "a(b"\n', "cannot be written as a Read rule"),
        ('[[protected]]\nvariable = "A-B"\n', "variable must be a shell variable name"),
    ],
)
def test_a_bad_protected_entry_is_an_error(tmp_path, workflow_text, expected):
    reg = broken(tmp_path, workflow_text)
    with pytest.raises(ProtectedError) as caught:
        deny_rules(env_for(reg, tmp_path))
    assert expected in str(caught.value)
    assert str(tmp_path / "p1" / "workflow.toml") in str(caught.value)


@pytest.mark.parametrize("value", ["/srv/sealed*", "/srv/a)b", "/srv/sealed/../x", "/srv/sea[led"])
def test_a_variable_folder_that_cannot_be_a_rule_is_refused_without_its_value(tmp_path, value):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'variable = "SEALED_DIR"'))
    with pytest.raises(ProtectedError) as caught:
        deny_rules(env_for(reg, tmp_path, SEALED_DIR=value))
    message = str(caught.value)
    assert "protected entry 1: the folder SEALED_DIR holds cannot be written as a Read rule" in message
    assert "/srv" not in message  # the value names the protected folder, so it is never repeated


def test_a_variable_that_is_not_set_is_an_error(tmp_path):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'variable = "SEALED_DIR"'))
    with pytest.raises(ProtectedError) as caught:
        deny_rules(env_for(reg, tmp_path))
    assert "SEALED_DIR is not set" in str(caught.value)


def test_a_variable_that_holds_a_relative_path_is_an_error(tmp_path):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'variable = "SEALED_DIR"'))
    with pytest.raises(ProtectedError) as caught:
        deny_rules(env_for(reg, tmp_path, SEALED_DIR="sealed"))
    assert "SEALED_DIR does not hold an absolute path" in str(caught.value)


def test_a_missing_profile_folder_is_an_error(tmp_path):
    reg = registry(tmp_path / "r.toml", tmp_path / "gone")
    with pytest.raises(ProtectedError) as caught:
        deny_rules(env_for(reg, tmp_path))
    assert f"cannot read {tmp_path / 'gone' / 'workflow.toml'}" in str(caught.value)


@pytest.mark.parametrize(
    "registry_text, expected",
    [
        ("[[profile]\n", "cannot parse"),
        ('[[profile]]\nroots = ["/x"]\n', "profile 1 has no path"),
        ('[[profile]]\npath = "relative/p"\nroots = []\n', "must be absolute"),
        ('profile = "p"\n', "`profile` must be [[profile]] tables"),
    ],
)
def test_a_bad_registry_is_an_error(tmp_path, registry_text, expected):
    reg = tmp_path / "r.toml"
    reg.write_text(registry_text)
    with pytest.raises(ProtectedError) as caught:
        deny_rules(env_for(reg, tmp_path))
    assert expected in str(caught.value) and str(reg) in str(caught.value)


def test_a_registry_that_is_not_a_file_is_an_error(tmp_path):
    reg = tmp_path / "r.toml"
    reg.mkdir()
    with pytest.raises(ProtectedError) as caught:
        deny_rules(env_for(reg, tmp_path))
    assert f"cannot read {reg}" in str(caught.value)


def test_the_default_environment_is_the_process_environment(tmp_path, monkeypatch):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'needle = "alpha"'))
    monkeypatch.setenv("PDLC_REGISTRY", str(reg))
    assert deny_rules() == ["Read(//**/*alpha*)"]
    assert os.environ["PDLC_REGISTRY"] == str(reg)


def test_protection_covers_paths_by_needle_in_any_case_and_by_folder(tmp_path):
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'needle = "acme-sealed"', 'variable = "SEALED_DIR"'))
    guard = protection(env_for(reg, tmp_path, SEALED_DIR="/data/sealed/"))
    assert guard.rules == tuple(deny_rules(env_for(reg, tmp_path, SEALED_DIR="/data/sealed/")))
    for path in ("/home/u/.acme-sealed/a.md", "/x/OLD-Acme-Sealed-notes.md", "/data/sealed", "/data/sealed/a/b.md"):
        assert guard.covers(path), path
    for path in ("/home/u/acme-seal/a.md", "/data/sealed-other/a.md", "/data"):
        assert not guard.covers(path), path


def test_no_registry_means_nothing_is_covered(tmp_path):
    guard = protection(env_for(tmp_path / "missing.toml", tmp_path))
    assert guard.rules == () and not guard.covers("/anything")


def test_path_needles_and_folders_are_written_with_single_slashes(tmp_path):
    reg = registry(tmp_path / "r.toml", profile(
        tmp_path / "p1", 'needle = "/srv//sealed"', 'needle = "//opt/sealed/"', 'needle = "notes//kept"',
        'variable = "SEALED_DIR"'))
    guard = protection(env_for(reg, tmp_path, SEALED_DIR="//data//sealed"))
    assert guard.rules == (
        "Read(//srv/sealed/**)", "Read(//opt/sealed/**)", "Read(//**/notes/kept/**)", "Read(//data/sealed/**)",
    )
    assert guard.covers("/data/sealed/a.md")


ALIASED = ["/tmp/sealed", "/var/sealed", "/etc/sealed", "/TMP/sealed", "//var//sealed", "/tmp"]


@pytest.mark.parametrize("folder", ALIASED)
def test_a_variable_folder_under_a_macos_alias_is_refused(tmp_path, monkeypatch, folder):
    # On macOS /tmp, /var and /etc are links to /private/..., and covers() judges
    # text, so /tmp/x would not cover /private/tmp/x. Nothing is looked up.
    monkeypatch.setattr(sys, "platform", "darwin")
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'variable = "SEALED_DIR"'))
    with pytest.raises(ProtectedError) as caught:
        deny_rules(env_for(reg, tmp_path, SEALED_DIR=folder))
    message = str(caught.value)
    assert "protected entry 1: SEALED_DIR names a folder under /tmp, /var or /etc, which macOS links to /private" in message
    assert "sealed" not in message.replace(str(tmp_path), "")  # the variable's value is never repeated


@pytest.mark.parametrize("needle", ["/tmp/sealed", "/etc/sealed"])
def test_an_absolute_needle_under_a_macos_alias_is_refused(tmp_path, monkeypatch, needle):
    monkeypatch.setattr(sys, "platform", "darwin")
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", f'needle = "{needle}"'))
    with pytest.raises(ProtectedError, match="protected entry 1: the needle names a folder under /tmp, /var or /etc"):
        deny_rules(env_for(reg, tmp_path))


@pytest.mark.parametrize("folder, platform", [
    ("/private/tmp/sealed", "darwin"), ("/tmpfiles/sealed", "darwin"), ("/variety/sealed", "darwin"),
    ("/tmp/sealed", "linux"),
])
def test_a_folder_outside_the_aliases_or_off_macos_passes(tmp_path, monkeypatch, folder, platform):
    monkeypatch.setattr(sys, "platform", platform)
    reg = registry(tmp_path / "r.toml", profile(tmp_path / "p1", 'variable = "SEALED_DIR"'))
    assert deny_rules(env_for(reg, tmp_path, SEALED_DIR=folder)) == [f"Read(/{folder}/**)"]


def test_covers_reads_repeated_slashes_as_one():
    guard = Protection(folders=(("/guarded", "G"), ("/a/guarded", "A")), needles=("notes//sealed",))
    assert guard.covers("//guarded/x")
    assert guard.covers("/a//guarded/x")
    assert guard.covers("/b/notes/sealed/x")
    assert not guard.covers("/a/guarded-not/x")


def test_a_path_or_rule_under_a_variable_folder_is_shown_by_the_variable():
    guard = Protection(rules=("Read(//srv/sealed/**)", "Read(//**/*kept*)"), needles=("kept",),
                       folders=(("/srv/sealed", "SEALED_DIR"),))
    assert guard.shown("/srv/sealed") == "$SEALED_DIR"
    assert guard.shown("//SRV/Sealed//notes/a.md") == "$SEALED_DIR/notes/a.md"
    assert guard.shown("/srv/sealed/../x") == "$SEALED_DIR/../x"
    assert guard.shown("/srv/sealed/notes/") == "$SEALED_DIR/notes/"
    # A needle is written in the profile, so a path it covers is shown as it is.
    assert guard.shown("/home/u/kept/a.md") == "/home/u/kept/a.md"
    assert guard.shown("/srv/sealed-other") == "/srv/sealed-other"
    assert guard.shown_rule("Read(//srv/sealed/**)") == "Read(/$SEALED_DIR/**)"
    assert guard.shown_rule("Read(//**/*kept*)") == "Read(//**/*kept*)"


def test_a_path_that_reaches_a_variable_folder_through_dot_dot_is_shown_by_the_variable():
    guard = Protection(folders=(("/home/u/notes/vault", "VAULT_DIR"),))
    assert guard.shown("/home/u/other/../notes/vault/x.md") == "$VAULT_DIR/x.md"
    assert guard.shown("/home/u/other/../notes//vault") == "$VAULT_DIR"
    # Text that enters the folder and leaves it again still names it.
    assert guard.shown("/home/u/x/../notes/vault/../../b") == "$VAULT_DIR/../../b"
    assert guard.shown("/home/u/notes/x/../other") == "/home/u/notes/x/../other"


def test_free_text_that_names_a_variable_folder_is_withheld():
    guard = Protection(needles=("kept",), folders=(("/srv/sealed", "SEALED_DIR"),))
    assert guard.shown_text("error: //SRV/Sealed/x.md not found", "/home/u") == WITHHELD
    assert guard.shown_text("error: /srv//sealed/x.md not found", "/home/u") == WITHHELD
    # A shell or tool that joins "." into a path prints these.
    assert guard.shown_text("err: /srv/./sealed/x.md", "/home/u") == WITHHELD
    assert guard.shown_text("err: /./srv/./sealed", "/home/u") == WITHHELD
    assert guard.shown_text("err: /srv/././sealed", "/home/u") == WITHHELD
    # A needle is written in the profile, so text naming it is shown as it is.
    assert guard.shown_text("error: /home/u/kept/a.md", "/home/u") == "error: /home/u/kept/a.md"
    assert guard.shown_text("error: /srv/other", "/home/u") == "error: /srv/other"


@pytest.mark.parametrize("home", ["/home/u", "/home/u/", "//home//U"])
def test_free_text_that_names_a_variable_folder_from_home_is_withheld(home):
    # claude-kit prints ~/ paths.
    guard = Protection(folders=(("/home/u/notes/vault/", "SEALED_DIR"),))
    assert guard.shown_text("kits.conf: ~/notes/vault/x.md not found", home) == WITHHELD
    assert guard.shown_text("err: ~/./notes/vault/a.md", home) == WITHHELD
    # A folder written with a trailing slash is found in text that names it without one.
    assert guard.shown_text("cannot open ~/notes/vault: denied", home) == WITHHELD
    assert guard.shown_text("cannot open /home/u/notes/vault: denied", home) == WITHHELD
    assert guard.shown_text("kits.conf: ~/notes/other/x.md not found", home) == "kits.conf: ~/notes/other/x.md not found"


def test_free_text_from_home_is_kept_when_the_folder_is_outside_home():
    guard = Protection(folders=(("/srv/notes/vault", "SEALED_DIR"),))
    assert guard.shown_text("~/notes/vault/x.md", "/srv/note") == "~/notes/vault/x.md"
    assert guard.shown_text("~/vault/x.md", "/srv/notes/vault/x") == "~/vault/x.md"
    # Every folder is under a HOME of /.
    assert guard.shown_text("~/srv/notes/vault/x.md", "/") == WITHHELD


@pytest.mark.parametrize("platform, withheld", [("darwin", True), ("linux", False)])
def test_free_text_that_names_a_variable_folder_in_either_data_volume_form_is_withheld(monkeypatch, platform,
                                                                                      withheld):
    monkeypatch.setattr(sys, "platform", platform)
    written_long = Protection(folders=(("/System/Volumes/Data/srv/sealed", "SEALED_DIR"),))
    assert (written_long.shown_text("error: /srv/sealed/x.md", "/home/u") == WITHHELD) is withheld
    assert written_long.shown_text("error: /System/Volumes/Data/srv/sealed/x.md", "/home/u") == WITHHELD
    written_plain = Protection(folders=(("/srv/sealed", "SEALED_DIR"),))
    assert written_plain.shown_text("error: /System/Volumes/Data/srv/sealed/x.md", "/home/u") == WITHHELD


@pytest.mark.parametrize("text", ["error: /srv/other/../sealed/x.md", "error: ../sealed/x.md", "error: /srv/.."])
def test_free_text_with_a_dot_dot_path_is_withheld_while_a_folder_is_protected(text):
    # Free text cannot be parsed into paths, so a ".." that may reach the folder withholds it all.
    assert Protection(folders=(("/srv/sealed", "SEALED_DIR"),)).shown_text(text, "/home/u") == WITHHELD
    assert Protection(needles=("kept",)).shown_text(text, "/home/u") == text


def test_free_text_with_dots_outside_a_path_is_kept():
    guard = Protection(folders=(("/srv/sealed", "SEALED_DIR"),))
    assert guard.shown_text("loading kits.. done", "/home/u") == "loading kits.. done"


@pytest.mark.parametrize("folder, text", [
    ("/srv/sealed/x.md", "err: /srv/sealed./x.md"),
    ("/srv/sealed/x.md", "err: /srv/.sealed/x.md"),
    # A "." that starts a word is not a segment: dropping it would join "old " and "/configure".
    ("/srv/old /configure", "ls /srv/old ./configure"),
])
def test_free_text_with_a_dot_inside_a_name_is_kept(folder, text):
    # Only a "." that is a whole segment is dropped; "sealed." and ".sealed" are other names.
    assert Protection(folders=((folder, "SEALED_DIR"),)).shown_text(text, "/home/u") == text


def test_covers_folds_case_and_unicode_as_a_macos_disk_does():
    # APFS ignores normalization and folds case more widely than str.lower():
    # a long s reaches "sealed", and NFC and NFD spellings name one folder.
    guard = Protection(needles=("café-notes",), folders=(("/srv/sealed", "SEALED_DIR"), ("/srv/caf\u00e9", "CAFE_DIR")))
    assert guard.covers("/srv/\u017fealed/x.md")
    assert guard.shown("/srv/\u017fealed/x.md") == "$SEALED_DIR/x.md"
    assert guard.covers("/srv/cafe\u0301/x.md")
    assert guard.covers("/home/u/CAFE\u0301-NOTES/a.md")
    assert not guard.covers("/srv/sealer/x.md")


@pytest.mark.parametrize("platform, covered", [("darwin", True), ("linux", False)])
def test_the_macos_data_volume_names_the_same_folder(monkeypatch, platform, covered):
    # On macOS the data volume's firmlink makes /System/Volumes/Data/<path> reach <path>.
    monkeypatch.setattr(sys, "platform", platform)
    guard = Protection(folders=(("/srv/sealed", "SEALED_DIR"), ("/System/Volumes/Data/opt/kept", "KEPT_DIR")))
    assert guard.covers("/System/Volumes/Data/srv/sealed/x.md") is covered
    assert guard.covers("//system/volumes/DATA/srv/sealed") is covered
    assert guard.covers("/opt/kept/y.md") is covered
    assert guard.covers("/System/Volumes/Data/opt/kept/y.md")
    if covered:
        assert guard.shown("/System/Volumes/Data/srv/sealed/x.md") == "$SEALED_DIR/x.md"
    assert not guard.covers("/System/Volumes/Data/srv/other")


@pytest.mark.parametrize("platform, covered", [("darwin", True), ("linux", False)])
def test_an_absolute_needle_matches_in_either_data_volume_form(monkeypatch, platform, covered):
    monkeypatch.setattr(sys, "platform", platform)
    written_long = Protection(needles=("/System/Volumes/Data/srv/sealed",))
    assert written_long.covers("/srv/sealed/x.md") is covered
    assert written_long.covers("/SRV/sealed") is covered
    assert written_long.covers("/System/Volumes/Data/srv/sealed/x.md")
    # A plain needle is found inside the longer form as text on any system.
    assert Protection(needles=("/srv/sealed",)).covers("/System/Volumes/Data/srv/sealed/x.md")
    assert not written_long.covers("/srv/other/x.md")


def test_a_registry_that_is_a_fifo_is_refused_without_hanging(tmp_path):
    fifo = tmp_path / "r.toml"
    os.mkfifo(fifo)
    outcome = []

    def read():
        try:
            deny_rules(env_for(fifo, tmp_path))
        except ProtectedError as exc:
            outcome.append(str(exc))

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(5)
    if reader.is_alive():
        with open(fifo, "w"):  # let the stuck read finish, then fail
            pass
        pytest.fail("reading a FIFO registry hung")
    assert outcome == [f"cannot read {fifo}: not a regular file"]
