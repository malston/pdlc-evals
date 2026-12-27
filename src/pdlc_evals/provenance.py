"""The instruction and settings files a run loads, hashed, so a result records what shaped it.

loaded_files() looks only at the locations Claude Code's docs give, and
lists the files that exist there when the run starts:

    managed      <system dir>/CLAUDE.md, managed-settings.json, managed-settings.d/*.json,
                 and the com.anthropic.claudecode managed preferences on macOS
    user         <config dir>/CLAUDE.md, rules/**/*.md, settings.json, and
                 remote-settings.json, the cached server-managed settings
    project      CLAUDE.md, CLAUDE.local.md, .claude/CLAUDE.md, AGENTS.md,
                 .claude/AGENTS.md, .claude/rules/**/*.md, .claude/settings.json,
                 .claude/settings.local.json, all in the product folder

plus the files the memory files import with @path, which the memory docs
describe: relative to the importing file, outside code spans and fenced
blocks, "\\ " for a space, at most four hops. Memory files above the product
are left out, since the case settings exclude them. A path-scoped rule is
listed even though it loads only when a matching file is opened.

A path the user's [[protected]] entries cover is listed as "skipped: protected"
and never opened, listed or stat-ed, since the harness must not read a
protected folder. Each path is judged from its text before anything touches
it, and a symlink's target text is judged at each hop before it is followed;
nothing is resolved, since resolving stats every part of a path.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import pwd
import re
import stat
import sys
from pathlib import Path

from .protected import Protection, read_rule

SYSTEM_DIR = Path("/Library/Application Support/ClaudeCode" if sys.platform == "darwin" else "/etc/claude-code")
# The managed-settings docs name the com.anthropic.claudecode managed
# preferences domain but no file. macOS keeps a configuration profile's
# managed preferences here, for every user and in a folder for each user.
MANAGED_PREFERENCES = Path("/Library/Managed Preferences")
PREFERENCES_FILE = "com.anthropic.claudecode.plist"
# "A startup that runs on the cache at ~/.claude/remote-settings.json"
# (server-managed settings docs); CLAUDE_CONFIG_DIR moves ~/.claude.
REMOTE_SETTINGS = "remote-settings.json"
PROJECT_MEMORY = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", "AGENTS.md", ".claude/AGENTS.md")
PROJECT_SETTINGS = (".claude/settings.json", ".claude/settings.local.json")
MAX_HOPS = 4
# Linux's MAXSYMLINKS; a longer chain is a loop or not worth following.
MAX_LINKS = 40

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
CODE_SPAN = re.compile(r"(`+).*?\1")
IMPORT = re.compile(r"(?:^|(?<=\s))@((?:\\ |\S)+)")


class _Finder:
    """Finds files without looking up, listing or opening anything a protection covers.

    real() walks a path from / one part at a time, the way the kernel would,
    but judges each prefix by its text before the disk sees it. A link's
    target is spliced in part by part, so each part of it is judged the
    same way before anything is looked up. Every lookup, listing, open and hash then uses the link-free
    path it returns, so the kernel never follows a link the walk has not
    judged. A link in a parent folder is caught as well as one at the end.
    """

    def __init__(self, protection: Protection):
        self.protection = protection
        self.skipped: set[Path] = set()

    def _covered(self, path, shown: Path) -> bool:
        if self.protection.covers(path):
            self.skipped.add(shown)
            return True
        return False

    def real(self, path: Path, shown: Path) -> tuple[Path, int] | None:
        """(link-free path, mode) that path names, or None if it is missing, loops or is covered.

        A covered prefix or link target records shown, the name Claude Code
        would load the file by.
        """
        if self._covered(shown, shown):
            return None
        if not path.is_absolute():
            path = Path(os.getcwd()) / path
        pending = list(reversed(path.parts[1:]))
        real, mode, links = Path("/"), None, 0
        while pending:
            part = pending.pop()
            if part == "..":
                # real holds no links, so its parent is the folder .. names.
                real, mode = real.parent, None
                continue
            candidate = real / part
            if self._covered(candidate, shown):
                return None
            try:
                mode = os.lstat(candidate).st_mode
                if stat.S_ISLNK(mode):
                    links += 1
                    if links > MAX_LINKS:
                        return None
                    text = os.readlink(candidate)
                    if not text:
                        # The kernel finds nothing at an empty target.
                        return None
                    target = Path(text)
                    if target.is_absolute():
                        real, target_parts = Path("/"), target.parts[1:]
                    else:
                        target_parts = target.parts
                    pending.extend(reversed(target_parts))
                    mode = None
                    continue
            except OSError:
                return None
            real = candidate
        if mode is None:
            # The walk ended on / or after a "..", on a prefix already judged.
            try:
                mode = os.lstat(real).st_mode
            except OSError:
                return None
        return real, mode

    def files(self, paths) -> dict[Path, Path]:
        """{shown: real} for each of paths that is a regular file, or a link to one.

        shown is the path as given, or for a path holding "..", the file the
        walk found: collapsing ".." as text would name a different file when
        the part before it is a link. The memory docs say only that relative
        imports "resolve relative to the file containing the import", not
        whether ".." is collapsed as text first; this follows the kernel.
        Either way only judged paths are touched.
        """
        kept = {}
        for path in map(Path, paths):
            end = self.real(path, path)
            if end and stat.S_ISREG(end[1]):
                kept[end[0] if ".." in path.parts else path] = end[0]
        return kept

    def folder(self, folder: Path, suffix: str, recursive: bool) -> dict[Path, Path]:
        """{shown: real} for the files named *suffix in folder, and in its subfolders when recursive."""
        end = self.real(folder, folder)
        if not end or not stat.S_ISDIR(end[1]):
            return {}
        return dict(sorted(self._walk(folder, end[0], suffix, recursive, {end[0]}).items()))

    def _walk(self, shown: Path, real: Path, suffix: str, recursive: bool, walked: set[Path]) -> dict[Path, Path]:
        try:
            with os.scandir(real) as listing:
                names = [entry.name for entry in listing]
        except OSError:
            return {}
        found = {}
        for name in names:
            end = self.real(real / name, shown / name)
            if not end:
                continue
            target, mode = end
            if stat.S_ISDIR(mode) and recursive and target not in walked:
                walked.add(target)
                found.update(self._walk(shown / name, target, suffix, recursive, walked))
            elif stat.S_ISREG(mode) and name.endswith(suffix):
                found[shown / name] = target
        return found


def walk(path: Path, protection: Protection) -> tuple[Path | None, bool]:
    """(path's link-free form or None, whether a protected entry stopped the walk).

    None means path is missing, loops or is covered. path must be absolute.
    """
    finder = _Finder(protection)
    end = finder.real(Path(path), Path(path))
    return (end[0] if end else None), bool(finder.skipped)


def link_free(path: Path, protection: Protection) -> Path | None:
    """path's link-free form, by the same walk, or None if it is missing, loops or is covered."""
    return walk(path, protection)[0]


def with_real_locations(protection: Protection) -> Protection:
    """protection, plus the real location of each absolute entry whose parent folder is reached through a link.

    The walk builds link-free text, so an entry written through a linked
    folder (~/Dropbox on current macOS) would never match it. Only each
    entry's parent is walked, never the entry or anything in it, and a parent
    the protection covers is not walked at all. Each real location gets a
    deny rule of its own: the permissions docs say Claude Code applies a
    rule written through a linked folder at its real location only from
    v2.1.268, and nothing here checks the claude version. Raises
    ProtectedError for a real location no Read rule can name.
    """
    where = "a pdlc protected entry's real location"
    rules, folders, needles = list(protection.rules), list(protection.folders), list(protection.needles)

    def real_location(entry: str, label: str | None) -> str | None:
        parent = link_free(Path(entry).parent, protection)
        if parent is None or parent == Path(entry).parent:
            return None
        found = str(parent / Path(entry).name)
        rule = read_rule(found, where, label)
        if rule not in rules:
            rules.append(rule)
        return found

    for folder, variable in protection.folders:
        # The label stands in for the text, which names the protected folder.
        found = real_location(folder, f"the real location of the folder {variable} holds")
        if found and (found, variable) not in folders:
            folders.append((found, variable))
    for needle in protection.needles:
        found = real_location(needle, None) if needle.startswith("/") else None
        if found and found not in needles:
            needles.append(found)
    return dataclasses.replace(protection, rules=tuple(rules), folders=tuple(folders), needles=tuple(needles))


def _preference_files() -> list[Path]:
    return [MANAGED_PREFERENCES / PREFERENCES_FILE,
            MANAGED_PREFERENCES / pwd.getpwuid(os.getuid()).pw_name / PREFERENCES_FILE]


def _settings(finder: _Finder, product: Path | None, user_config_dir: Path, system_dir: Path) -> dict[Path, Path]:
    return {**finder.files([system_dir / "managed-settings.json"]),
            **finder.folder(system_dir / "managed-settings.d", ".json", recursive=False),
            **finder.files([*_preference_files(), user_config_dir / REMOTE_SETTINGS, user_config_dir / "settings.json",
                            *(product / name for name in PROJECT_SETTINGS if product)])}


def settings_files(product: Path, user_config_dir: Path,
                   protection: Protection = Protection()) -> tuple[dict[Path, Path], list[Path]]:
    """(found, covered) for the settings files a run loads.

    found maps each file that exists to its link-free path, the one to open;
    covered lists the paths a protection covers, which were never touched.
    """
    finder = _Finder(protection)
    return _settings(finder, product, user_config_dir, SYSTEM_DIR), sorted(finder.skipped)


def open_link_free(real: Path):
    """Open real, a link-free path from the walk, for reading, refusing a link put at its end since.

    O_NOFOLLOW refuses a link swapped in after the walk, and O_NONBLOCK keeps
    a FIFO swapped in from hanging the open. A link swapped into an earlier
    part is still a race.
    """
    descriptor = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def _imports(shown: Path, real: Path, home: str) -> list[Path]:
    """The files shown imports, in order, whether or not they exist; real is the path to read.

    A relative import is joined to shown's folder as text, and the walk
    settles any .. in it. The memory docs do not say whether a memory file
    that is a link reads its imports from the link's folder or its
    target's; this uses the link's, the path Claude Code was given.
    """
    try:
        with open_link_free(real) as handle:
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    found, fence = [], None
    for line in text.splitlines():
        opened = FENCE.match(line)
        if fence is not None:
            if opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= len(fence):
                fence = None
            continue
        if opened:
            fence = opened.group(1)
            continue
        for match in IMPORT.finditer(CODE_SPAN.sub("", line)):
            target = match.group(1).replace("\\ ", " ")
            found.append(Path(home) / target[2:] if target.startswith("~/") else shown.parent / target)
    return found


def _sha256(real: Path) -> str:
    try:
        with open_link_free(real) as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError as exc:
        return f"error: {exc}"


def _instructions(finder: _Finder, product: Path | None, user_config_dir: Path, home: str,
                  system_dir: Path) -> dict[Path, Path]:
    layer = {**finder.files([system_dir / "CLAUDE.md", user_config_dir / "CLAUDE.md",
                             *(product / name for name in PROJECT_MEMORY if product)]),
             **finder.folder(user_config_dir / "rules", ".md", recursive=True),
             **(finder.folder(product / ".claude" / "rules", ".md", recursive=True) if product else {})}
    seen: dict[Path, Path] = {}
    for _ in range(MAX_HOPS):
        seen.update(layer)
        imported = finder.files(t for shown, real in layer.items() for t in _imports(shown, real, home))
        layer = {shown: real for shown, real in imported.items() if shown not in seen}
    return {**seen, **layer}


def _hashes(finder: _Finder, found: dict[Path, Path]) -> dict[str, str]:
    hashes = {str(shown): _sha256(real) for shown, real in found.items()}
    # A path under a variable's folder is keyed by the variable, never the folder's text.
    hashes.update({finder.protection.shown(path): "skipped: protected" for path in finder.skipped})
    return dict(sorted(hashes.items()))


def outside_files(user_config_dir: Path, home: str, protection: Protection = Protection()) -> tuple[dict[str, str], dict[str, str]]:
    """(instruction files, settings files) that a run loads from outside the project, each as loaded_files() lists them.

    A file that is both, such as a settings file an instruction file imports, is in both.
    """
    instructions, settings = _Finder(protection), _Finder(protection)
    return (_hashes(instructions, _instructions(instructions, None, user_config_dir, home, SYSTEM_DIR)),
            _hashes(settings, _settings(settings, None, user_config_dir, SYSTEM_DIR)))


def loaded_files(product: Path, user_config_dir: Path, home: str, system_dir: Path | None = None,
                 protection: Protection = Protection()) -> dict[str, str]:
    """{path: SHA-256 hex} for each file found, sorted by path.

    A path the user's protection covers is recorded as "skipped: protected"
    and never opened, nor even checked for existence.
    """
    system_dir = SYSTEM_DIR if system_dir is None else system_dir
    finder = _Finder(protection)
    return _hashes(finder, {**_settings(finder, product, user_config_dir, system_dir),
                            **_instructions(finder, product, user_config_dir, home, system_dir)})
