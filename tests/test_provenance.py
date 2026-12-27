"""The instruction and settings files a run loads, hashed for the result."""

import hashlib
import os
import plistlib
import pwd
from pathlib import Path

import pytest

from conftest import reached, touched, within
from pdlc_evals import provenance
from pdlc_evals.protected import Protection, ProtectedError, protection
from pdlc_evals.provenance import loaded_files, outside_files


def write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def layout(tmp_path):
    return tmp_path / "work" / "product", tmp_path / "config", tmp_path / "home", tmp_path / "system"


def guard_for(tmp_path, *entries, **env):
    """The protection one profile with these [[protected]] tables gives, with env set."""
    profile = tmp_path / "p1"
    profile.mkdir()
    tables = "".join(f"[[protected]]\n{entry}\n" for entry in entries)
    (profile / "workflow.toml").write_text(f'owner = "the owner"\n{tables}')
    reg = tmp_path / "r.toml"
    reg.write_text(f'[[profile]]\npath = "{profile}"\nroots = ["/nowhere"]\n')
    return protection({"PDLC_REGISTRY": str(reg), "HOME": str(tmp_path / "home"), **env})


def test_every_documented_location_that_exists_is_hashed(tmp_path):
    product, config, home, system = layout(tmp_path)
    files = [
        write(system / "CLAUDE.md", "managed"),
        write(system / "managed-settings.json", "{}"),
        write(system / "managed-settings.d" / "10-team.json", "{}"),
        write(config / "CLAUDE.md", "user"),
        write(config / "settings.json", "{}"),
        write(config / "rules" / "style.md", "user rule"),
        write(config / "rules" / "deep" / "more.md", "user rule"),
        write(product / "CLAUDE.md", "project"),
        write(product / "CLAUDE.local.md", "local"),
        write(product / ".claude" / "CLAUDE.md", "project"),
        write(product / "AGENTS.md", "agents"),
        write(product / ".claude" / "AGENTS.md", "agents"),
        write(product / ".claude" / "rules" / "a.md", "rule"),
        write(product / ".claude" / "rules" / "sub" / "b.md", "rule"),
        write(product / ".claude" / "settings.json", "{}"),
        write(product / ".claude" / "settings.local.json", "{}"),
    ]
    write(product / ".claude" / "rules" / "notes.txt", "not a rule")
    write(system / "managed-settings.d" / "sub" / "20-nested.json", "{} is not a drop-in: the folder is not walked")
    write(config / "settings.local.json", "not read at user level")
    write(tmp_path / "work" / "CLAUDE.md", "above the product, excluded by the case settings")
    assert loaded_files(product, config, str(home), system) == {str(path): sha(path) for path in sorted(files)}


def test_nothing_is_listed_when_nothing_exists(tmp_path):
    product, config, home, system = layout(tmp_path)
    assert loaded_files(product, config, str(home), system) == {}


def test_imports_are_followed_from_memory_files(tmp_path):
    product, config, home, system = layout(tmp_path)
    relative = write(config / "shared" / "rel.md", "relative to the importing file")
    from_home = write(home / "notes" / "home.md", "from home")
    absolute = write(tmp_path / "abs.md", "absolute")
    spaced = write(config / "Design Docs" / "api.md", "spaced")
    in_rule = write(tmp_path / "from-rule.md", "imported by a rule")
    write(config / "rules" / "r.md", f"@{in_rule}\n")
    for name in ("span.md", "fenced.md", "quoted.md", "example.com"):
        write(config / name, "never imported")
    root = write(config / "CLAUDE.md", "\n".join([
        "Read @shared/rel.md and @~/notes/home.md and again @shared/../shared/rel.md",
        f"- @{absolute}",
        r"- API @Design\ Docs/api.md",
        "Not imports: `see @span.md here`, user@example.com, \"@quoted.md\", @missing.md",
        "```",
        "@fenced.md",
        "```",
    ]))
    found = loaded_files(product, config, str(home), system)
    expected = [root, relative, from_home, absolute, spaced, in_rule, config / "rules" / "r.md"]
    assert found == {str(path): sha(path) for path in sorted(expected)}


def test_instruction_files_and_settings_files_from_outside_the_project_are_told_apart(tmp_path, monkeypatch):
    _, config, home, system = layout(tmp_path)
    monkeypatch.setattr(provenance, "SYSTEM_DIR", system)
    managed, policy = write(system / "CLAUDE.md", "managed"), write(system / "managed-settings.json", "{}")
    memory = write(config / "CLAUDE.md", "@settings.json")
    rule = write(config / "rules" / "style.md", "user rule")
    settings, remote = write(config / "settings.json", "{}"), write(config / "remote-settings.json", "{}")
    # Imported, the settings file is read as instructions too.
    assert outside_files(config, str(home)) == ({str(path): sha(path) for path in (managed, memory, rule, settings)},
                                                {str(path): sha(path) for path in (policy, remote, settings)})


def test_imports_stop_after_four_hops_and_never_loop(tmp_path):
    product, config, home, system = layout(tmp_path)
    chain = [product / f"hop{n}.md" for n in range(1, 6)]
    for here, there in zip(chain, chain[1:]):
        write(here, f"@{there.name}\n")
    write(chain[-1], "@CLAUDE.md\n")
    root = write(product / "CLAUDE.md", "@hop1.md\n")
    found = loaded_files(product, config, str(home), system)
    assert set(found) == {str(root), *(str(path) for path in chain[:4])}


def test_a_protected_file_is_recorded_as_skipped_and_never_opened(tmp_path):
    product, config, home, system = layout(tmp_path)
    sealed = tmp_path / "sealed"
    secret = write(sealed / "secret.md", "never read")
    named = write(tmp_path / "Old-Acme-Sealed" / "notes.md", "never read")
    root = write(config / "CLAUDE.md", f"@{secret}\n@{named}\n")
    reg = tmp_path / "r.toml"
    (tmp_path / "p1").mkdir()
    (tmp_path / "p1" / "workflow.toml").write_text(
        'owner = "the owner"\n[[protected]]\nvariable = "SEALED_DIR"\n[[protected]]\nneedle = "acme-sealed"\n')
    reg.write_text(f'[[profile]]\npath = "{tmp_path / "p1"}"\nroots = ["/nowhere"]\n')
    guard = protection({"PDLC_REGISTRY": str(reg), "HOME": str(home), "SEALED_DIR": str(sealed)})
    # With no access at all, a hasher that looked first would see nothing to list.
    sealed.chmod(0)
    named.parent.chmod(0)
    try:
        found = loaded_files(product, config, str(home), system, guard)
    finally:
        sealed.chmod(0o755)
        named.parent.chmod(0o755)
    assert found == {str(root): sha(root), "$SEALED_DIR/secret.md": "skipped: protected", str(named): "skipped: protected"}


def test_a_protected_file_from_outside_the_project_is_skipped_on_its_own_side_and_never_opened(tmp_path):
    _, config, home, _ = layout(tmp_path)
    sealed, guard = sealed_tree(tmp_path)
    root = write(config / "CLAUDE.md", f"@{sealed / 'secret.md'}\n")
    (config / "settings.json").symlink_to(sealed / "settings.json")
    with touched() as seen:
        instructions, settings = outside_files(config, str(home), guard)
    assert reached(seen, sealed) == []
    assert instructions == {str(root): sha(root), "$SEALED_DIR/secret.md": "skipped: protected"}
    assert settings == {str(config / "settings.json"): "skipped: protected"}


def test_a_protected_name_under_rules_is_never_listed_or_stat_ed(tmp_path, monkeypatch):
    product, config, home, system = layout(tmp_path)
    kept = write(config / "rules" / "style.md", "user rule")
    write(config / "rules" / "Acme-Sealed-notes" / "inside.md", "never listed")
    write(config / "rules" / "old-acme-sealed.md", "never stat-ed")
    guard = guard_for(tmp_path, 'needle = "acme-sealed"')
    with touched() as seen:
        found = loaded_files(product, config, str(home), system, guard)
    assert found == {
        str(kept): sha(kept),
        str(config / "rules" / "Acme-Sealed-notes"): "skipped: protected",
        str(config / "rules" / "old-acme-sealed.md"): "skipped: protected",
    }
    assert seen and not [path for _, path in seen if "acme-sealed" in path.lower()]


def test_a_path_naming_the_protected_folder_in_other_letter_case_is_skipped(tmp_path, monkeypatch):
    product, config, home, system = layout(tmp_path)
    sealed = tmp_path / "sealed"
    write(sealed / "secret.md", "never read")
    other_case = tmp_path / "SEALED" / "secret.md"
    root = write(config / "CLAUDE.md", f"@{other_case}\n")
    guard = guard_for(tmp_path, 'variable = "SEALED_DIR"', SEALED_DIR=str(sealed))
    with touched() as seen:
        found = loaded_files(product, config, str(home), system, guard)
    assert found == {str(root): sha(root), "$SEALED_DIR/secret.md": "skipped: protected"}
    assert str(other_case) not in [path for _, path in seen]


def test_a_symlink_into_a_protected_folder_is_skipped(tmp_path):
    product, config, home, system = layout(tmp_path)
    sealed = tmp_path / "sealed"
    secret = write(sealed / "secret.md", "never read")
    outside = write(tmp_path / "shared" / "ok.md", "a shared rule")
    rules = config / "rules"
    rules.mkdir(parents=True)
    (rules / "link.md").symlink_to(secret)
    (rules / "linked-dir").symlink_to(sealed)
    (tmp_path / "hop.md").symlink_to(secret)
    (rules / "two-hops.md").symlink_to(tmp_path / "hop.md")
    (rules / "shared.md").symlink_to(outside)
    (rules / "shared-dir").symlink_to(outside.parent)
    (rules / "loop.md").symlink_to(rules / "loop.md")
    (rules / "back").symlink_to(rules)
    guard = guard_for(tmp_path, 'variable = "SEALED_DIR"', SEALED_DIR=str(sealed))
    sealed.chmod(0)
    try:
        # A walk that ignored its link bound would spin on loop.md forever.
        with touched() as seen:
            found = within(10, lambda: loaded_files(product, config, str(home), system, guard))
    finally:
        sealed.chmod(0o755)
    # Every listing and open goes to a link-free path, so the kernel follows no link the walk did not judge.
    assert [path for name, path in seen if name in ("scandir", "open") and os.path.realpath(path) != path] == []
    assert found == {
        str(rules / "link.md"): "skipped: protected",
        str(rules / "linked-dir"): "skipped: protected",
        str(rules / "two-hops.md"): "skipped: protected",
        str(rules / "shared.md"): sha(outside),
        str(rules / "shared-dir" / "ok.md"): sha(outside),
    }


def test_a_name_reached_through_a_linked_folder_is_judged_as_claude_code_names_it(tmp_path, monkeypatch):
    # rules/notes/sealed holds the needle notes/sealed; its target path does not.
    product, config, home, system = layout(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    write(elsewhere / "sealed" / "secret.md", "never listed")
    kept = write(elsewhere / "ok.md", "a rule")
    (config / "rules").mkdir(parents=True)
    (config / "rules" / "notes").symlink_to(elsewhere)
    guard = guard_for(tmp_path, 'needle = "notes/sealed"')
    with touched() as seen:
        found = loaded_files(product, config, str(home), system, guard)
    assert found == {
        str(config / "rules" / "notes" / "ok.md"): sha(kept),
        str(config / "rules" / "notes" / "sealed"): "skipped: protected",
    }
    assert not reached(seen, elsewhere / "sealed")


def test_a_covered_rules_folder_is_skipped_whole(tmp_path):
    product, config, home, system = layout(tmp_path)
    write(config / "rules" / "style.md", "never hashed")
    guard = guard_for(tmp_path, 'variable = "RULES_DIR"', RULES_DIR=str(config / "rules"))
    assert loaded_files(product, config, str(home), system, guard) == {"$RULES_DIR": "skipped: protected"}


def test_a_covered_drop_in_folder_is_skipped_whole(tmp_path):
    product, config, home, system = layout(tmp_path)
    write(system / "managed-settings.d" / "10-team.json", "{}")
    guard = guard_for(tmp_path, 'variable = "DROP_INS"', DROP_INS=str(system / "managed-settings.d"))
    assert loaded_files(product, config, str(home), system, guard) == {"$DROP_INS": "skipped: protected"}


def test_the_cached_server_settings_and_managed_preferences_are_hashed(tmp_path, monkeypatch):
    product, config, home, system = layout(tmp_path)
    preferences = tmp_path / "Managed Preferences"
    monkeypatch.setattr(provenance, "MANAGED_PREFERENCES", preferences)
    user = pwd.getpwuid(os.getuid()).pw_name
    files = [write(config / "remote-settings.json", "{}")]
    for path in (preferences / "com.anthropic.claudecode.plist", preferences / user / "com.anthropic.claudecode.plist"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(plistlib.dumps({"env": {}}))
        files.append(path)
    assert loaded_files(product, config, str(home), system) == {str(path): sha(path) for path in sorted(files)}


def sealed_tree(tmp_path):
    """A protected folder holding a file at each place a test may point into it."""
    sealed = tmp_path / "sealed"
    for name in ("CLAUDE.md", "settings.json", "secret.md", "rules/r.md", "inner/x.md"):
        write(sealed / name, "never read")
    return sealed, guard_for(tmp_path, 'variable = "SEALED_DIR"', SEALED_DIR=str(sealed))


def fingerprint(tmp_path, guard, config=None):
    product, default_config, home, system = layout(tmp_path)
    with touched() as seen:
        found = loaded_files(product, config or default_config, str(home), system, guard)
    return found, seen


def test_a_skipped_path_under_a_variable_folder_is_keyed_by_the_variable(tmp_path):
    product, config, home, system = layout(tmp_path)
    sealed, guard = sealed_tree(tmp_path)
    root = write(config / "CLAUDE.md", f"@{sealed}/notes.md\n@{sealed}\n")
    assert loaded_files(product, config, str(home), system, guard) == {
        str(root): sha(root), "$SEALED_DIR": "skipped: protected", "$SEALED_DIR/notes.md": "skipped: protected"}


def test_a_skipped_import_reaching_a_variable_folder_through_dot_dot_is_keyed_by_the_variable(tmp_path):
    product, config, home, system = layout(tmp_path)
    sealed = home / "notes" / "vault"
    write(sealed / "x.md", "never read")
    (home / "other").mkdir()
    guard = guard_for(tmp_path, 'variable = "SEALED_DIR"', SEALED_DIR=str(sealed))
    root = write(product / "CLAUDE.md", "@~/other/../notes/vault/x.md\n")
    with touched() as seen:
        found = loaded_files(product, config, str(home), system, guard)
    assert found == {str(root): sha(root), "$SEALED_DIR/x.md": "skipped: protected"}
    assert seen and reached(seen, sealed) == []


def test_an_entry_written_through_a_linked_parent_covers_its_real_location(tmp_path):
    # As ~/Dropbox links into ~/Library/CloudStorage on current macOS. The walk
    # reaches the real location, which the written entry never names.
    product, config, home, system = layout(tmp_path)
    real_parent = tmp_path / "CloudStorage"
    write(real_parent / "sealed" / "x.md", "never read")
    write(real_parent / "kept" / "y.md", "never read")
    (tmp_path / "Dropbox").symlink_to(real_parent)
    written = guard_for(tmp_path, 'variable = "SEALED_DIR"', f'needle = "{tmp_path / "Dropbox" / "kept"}"',
                        SEALED_DIR=str(tmp_path / "Dropbox" / "sealed"))
    root = write(config / "CLAUDE.md", f"@{real_parent / 'sealed' / 'x.md'}\n@{real_parent / 'kept' / 'y.md'}\n")
    with touched() as seen:
        guard = provenance.with_real_locations(written)
        found = loaded_files(product, config, str(home), system, guard)
    assert found == {str(root): sha(root), "$SEALED_DIR/x.md": "skipped: protected",
                     str(real_parent / "kept" / "y.md"): "skipped: protected"}
    assert seen and reached(seen, real_parent / "sealed") == [] and reached(seen, real_parent / "kept") == []
    # Claude Code applies a rule written through a linked folder at its real
    # location only from v2.1.268, so each real location gets its own rule.
    assert guard.rules == (*written.rules, f"Read(/{real_parent}/sealed/**)", f"Read(/{real_parent}/kept/**)")
    assert guard.shown_rule(f"Read(/{real_parent}/sealed/**)") == "Read(/$SEALED_DIR/**)"


def test_a_real_location_that_cannot_be_a_rule_is_refused_without_its_text(tmp_path):
    real_parent = tmp_path / "Cloud[1]"
    real_parent.mkdir()
    (tmp_path / "Dropbox").symlink_to(real_parent)
    written = guard_for(tmp_path, 'variable = "SEALED_DIR"', SEALED_DIR=str(tmp_path / "Dropbox" / "sealed"))
    with pytest.raises(ProtectedError) as caught:
        provenance.with_real_locations(written)
    assert str(caught.value) == ("a pdlc protected entry's real location: the real location of the folder "
                                 "SEALED_DIR holds cannot be written as a Read rule")


def test_a_parent_inside_another_protected_folder_is_not_walked(tmp_path):
    outer = tmp_path / "outer-sealed"
    (outer / "inner").mkdir(parents=True)
    written = guard_for(tmp_path, 'needle = "outer-sealed"', 'variable = "SEALED_DIR"',
                        SEALED_DIR=str(outer / "inner" / "sealed"))
    with touched() as seen:
        guard = provenance.with_real_locations(written)
    assert guard == written
    assert reached(seen, outer) == []


def test_a_relative_path_is_walked_from_the_working_folder(tmp_path, monkeypatch):
    sealed, guard = sealed_tree(tmp_path)
    write(tmp_path / "open.md", "readable")
    monkeypatch.chdir(tmp_path)
    finder = provenance._Finder(guard)
    assert finder.real(Path("open.md"), Path("open.md"))[0] == tmp_path / "open.md"
    with touched() as seen:
        assert finder.real(Path("sealed/secret.md"), Path("sealed/secret.md")) is None
    assert reached(seen, sealed) == []


def test_a_relative_import_is_read_from_the_folder_the_file_was_found_in(tmp_path):
    # The memory docs say only that relative imports "resolve relative to the
    # file containing the import". For a memory file that is a link, this
    # reads them from the folder holding the link, the path Claude Code was
    # given, not from the link's target's folder.
    product, config, home, system = layout(tmp_path)
    target = write(tmp_path / "elsewhere" / "CLAUDE.md", "@x.md\n")
    write(tmp_path / "elsewhere" / "x.md", "next to the link's target")
    near = write(config / "x.md", "next to the link")
    (config / "CLAUDE.md").symlink_to(target)
    assert loaded_files(product, config, str(home), system) == {str(config / "CLAUDE.md"): sha(target), str(near): sha(near)}


def test_a_link_swapped_in_after_the_walk_is_not_opened(tmp_path):
    # The walk hands on a link-free path; a link put there since is refused, not followed.
    target = write(tmp_path / "target.md", "@other.md\n")
    (tmp_path / "link.md").symlink_to(target)
    with touched() as seen:
        assert provenance._sha256(tmp_path / "link.md").startswith("error: ")
        assert provenance._imports(tmp_path / "link.md", tmp_path / "link.md", str(tmp_path)) == []
    assert [name for name, path in seen if path == str(tmp_path / "link.md")] == ["open", "open"]


def test_the_descriptor_is_closed_when_it_cannot_become_a_file(tmp_path, monkeypatch):
    target = write(tmp_path / "target.md", "text")
    opened = []
    real_open = os.open

    def recording_open(*args, **kwargs):
        opened.append(real_open(*args, **kwargs))
        return opened[-1]

    def failing_fdopen(*args, **kwargs):
        raise OSError("fdopen failed")

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "fdopen", failing_fdopen)
    with pytest.raises(OSError, match="fdopen failed"):
        provenance.open_link_free(target)
    monkeypatch.undo()
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_a_fifo_swapped_in_after_the_walk_does_not_hang_the_open(tmp_path):
    fifo = tmp_path / "swapped.md"
    os.mkfifo(fifo)

    def release():
        with open(fifo, "w"):  # let a stuck open finish
            pass

    assert within(5, lambda: provenance._sha256(fifo), release) == hashlib.sha256(b"").hexdigest()


def test_an_empty_link_target_is_missing(tmp_path):
    try:
        os.symlink("", tmp_path / "empty")
    except OSError:
        pytest.skip("this system refuses a link with an empty target")
    assert provenance._Finder(Protection()).real(tmp_path / "empty", tmp_path / "empty") is None


def test_a_linked_project_claude_folder_is_never_entered(tmp_path):
    product, config, home, system = layout(tmp_path)
    sealed, guard = sealed_tree(tmp_path)
    product.mkdir(parents=True)
    (product / ".claude").symlink_to(sealed)
    found, seen = fingerprint(tmp_path, guard)
    assert found == {str(product / ".claude" / name): "skipped: protected"
                     for name in ("AGENTS.md", "CLAUDE.md", "rules", "settings.json", "settings.local.json")}
    assert seen and reached(seen, sealed) == []


def test_a_second_hop_in_a_parent_folder_is_judged(tmp_path):
    product, config, home, system = layout(tmp_path)
    sealed, guard = sealed_tree(tmp_path)
    (tmp_path / "mid").symlink_to(sealed)
    (config / "rules").mkdir(parents=True)
    # The first hop's text, <tmp>/mid/inner, names no protected folder; mid is a link into one.
    (config / "rules" / "sub").symlink_to(tmp_path / "mid" / "inner")
    found, seen = fingerprint(tmp_path, guard)
    assert found == {str(config / "rules" / "sub"): "skipped: protected"}
    assert seen and reached(seen, sealed) == []


def test_an_import_through_a_linked_folder_is_skipped(tmp_path):
    product, config, home, system = layout(tmp_path)
    sealed, guard = sealed_tree(tmp_path)
    (tmp_path / "alias").symlink_to(sealed)
    root = write(config / "CLAUDE.md", "@../alias/secret.md\n")
    found, seen = fingerprint(tmp_path, guard)
    # A skipped path holding ".." keeps its written form; it was never walked to the end.
    assert found == {str(root): sha(root), str(config / ".." / "alias" / "secret.md"): "skipped: protected"}
    assert seen and reached(seen, sealed) == []


def test_a_link_target_written_with_a_leading_double_slash_is_judged(tmp_path):
    product, config, home, system = layout(tmp_path)
    sealed, guard = sealed_tree(tmp_path)
    (config / "rules").mkdir(parents=True)
    os.symlink("/" + str(sealed / "secret.md"), config / "rules" / "d.md")
    found, seen = fingerprint(tmp_path, guard)
    assert found == {str(config / "rules" / "d.md"): "skipped: protected"}
    assert seen and reached(seen, sealed) == []


def test_a_config_dir_reached_through_a_link_is_never_entered(tmp_path):
    sealed, guard = sealed_tree(tmp_path)
    linked = tmp_path / "linked-config"
    linked.symlink_to(sealed)
    found, seen = fingerprint(tmp_path, guard, config=linked)
    assert found == {str(linked / name): "skipped: protected"
                     for name in ("CLAUDE.md", "remote-settings.json", "rules", "settings.json")}
    assert seen and reached(seen, sealed) == []


def test_an_import_naming_a_folder_or_a_fifo_is_left_out(tmp_path):
    product, config, home, system = layout(tmp_path)
    (config / "a-folder").mkdir(parents=True)
    fifo = config / "a-fifo"
    os.mkfifo(fifo)
    root = write(config / "CLAUDE.md", "@a-folder\n@a-fifo\n")

    def release():
        with open(fifo, "w"):  # let a stuck read finish
            pass

    found = within(5, lambda: loaded_files(product, config, str(home), system), release)
    assert found == {str(root): sha(root)}


def test_a_relative_link_that_climbs_into_the_protected_folder_is_judged(tmp_path):
    # Neither the link's text, ../../sealed, nor the path it is read from names
    # the folder; only the walk's prefix after the two ".." parts does.
    product, config, home, system = layout(tmp_path)
    sealed, guard = sealed_tree(tmp_path)
    (config / "rules").mkdir(parents=True)
    os.symlink("../../sealed/rules", config / "rules" / "up")
    found, seen = fingerprint(tmp_path, guard)
    assert found == {str(config / "rules" / "up"): "skipped: protected"}
    assert seen and reached(seen, sealed) == []


def test_dot_dot_after_a_link_steps_back_from_where_the_link_leads(tmp_path):
    # config/link leads to <tmp>/a/b, so link/.. is <tmp>/a, not config, and the
    # import below names <tmp>/a/sealed/x.md. Collapsing the text would say config/sealed/x.md.
    product, config, home, system = layout(tmp_path)
    sealed = tmp_path / "a" / "sealed"
    write(sealed / "x.md", "never read")
    (tmp_path / "a" / "b").mkdir()
    near = write(tmp_path / "a" / "near.md", "next to the protected folder")
    write(config / "near.md", "the file a textual collapse would name")
    config.mkdir(parents=True, exist_ok=True)
    (config / "link").symlink_to(tmp_path / "a" / "b")
    root = write(config / "CLAUDE.md", "@link/../sealed/x.md\n@link/../near.md\n")
    guard = guard_for(tmp_path, 'variable = "SEALED_DIR"', SEALED_DIR=str(sealed))
    found, seen = fingerprint(tmp_path, guard)
    assert found == {
        str(root): sha(root),
        str(config / "link" / ".." / "sealed" / "x.md"): "skipped: protected",
        # A path holding ".." is keyed by the file the walk found.
        str(near): sha(near),
    }
    assert seen and reached(seen, sealed) == []
