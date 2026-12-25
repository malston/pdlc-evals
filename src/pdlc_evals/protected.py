"""Read deny rules for the folders the user's pdlc profiles protect.

Each case has its own pdlc registry, so in a run the plugin's Bash guard knows
nothing of the folders the user's real profiles protect. deny_rules() reads
the user's real registry and each profile's workflow.toml, and never the
protected folders themselves, and turns every [[protected]] entry into
Read deny rules for the case's settings:

    needle = "sealed"           Read(//**/*sealed*)      any file or folder whose name contains it
    needle = "notes/sealed"     Read(//**/notes/sealed/**)  a relative path, at any depth
    needle = "/srv/sealed"      Read(//srv/sealed/**)    an absolute path
    variable = "SEALED_DIR"     Read(//<its value>/**)   the folder the variable holds

The plugin's guard matches a needle as a substring of the command, in any
case. The permissions docs say "* matches within a single path segment and
can appear at any position", "A pattern that matches a directory also
matches the files under it", and that Read(//**/.env) blocks "any .env
anywhere on the filesystem"; // starts an absolute path. Rules match by
case, unlike the guard. The
sandbox reference lists "Read(path) deny rules" among the permission rules
Claude Code applies to sandboxed commands, so the rules cover Bash as well
as the Read tool.

The registry and profile keys follow the plugin's lib/pdlc_profile.py. Any
problem raises ProtectedError, and so does a variable that is not set, since
then no rule can name its folder.
"""

from __future__ import annotations

import os
import posixpath
import re
import stat
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

DEFAULT_REGISTRY = "~/.config/pdlc/profiles.toml"
PROTECTED_KEYS = {"needle", "variable", "message"}
VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# gitignore pattern characters, which would widen or narrow a rule, and
# parentheses. The settings docs say "parentheses inside the content are
# literal", but no doc shows one inside a Read path, so refuse them, as the
# launcher does for its Edit rules.
PATTERN_CHARS = set("*?[]\\()")


# On macOS these are links to /private/tmp, /private/var and /private/etc.
# covers() judges text, and the walk reaches the /private path, so an entry
# written under one of these would not cover what it names. Linux has no
# such links. Refusing the entry needs no disk lookup.
MACOS_ALIASES = ("/tmp", "/var", "/etc")
# On macOS the data volume's firmlink makes /System/Volumes/Data/<path> reach <path>.
DATA_VOLUME = ("system", "volumes", "data")
# Shown in place of free text, such as a child's stderr, that names a variable's folder.
WITHHELD = "(withheld: it names a pdlc protected folder)"


class ProtectedError(ValueError):
    """The registry, a profile, or a protected entry cannot be turned into rules."""


@dataclass(frozen=True)
class Protection:
    """What the user's [[protected]] entries cover, for code that must not open those folders."""

    rules: tuple[str, ...] = ()
    # Each needle, ~ expanded; a path containing one, in any case, is covered.
    needles: tuple[str, ...] = ()
    # (folder, variable) for each variable's folder; the folder and everything
    # under it is covered. The variable names the folder wherever a message or
    # a record would show it, since the value names the protected folder.
    folders: tuple[tuple[str, str], ...] = ()

    def covers(self, path) -> bool:
        """Whether path is protected, judged from its text alone, so nothing is opened.

        Names compare as a macOS disk compares them: in any case, folded more
        widely than str.lower(), and in any Unicode normalization. Repeated
        slashes count as one, so //x names /x, and on macOS a path under
        /System/Volumes/Data names the path without it, for a needle and a
        folder alike. A needle is matched without the prefix, which also
        finds it inside a path written with it. A ".." is kept, not
        collapsed, so a path that passes through a protected folder is
        covered.
        """
        text = _fold(_one_slash(os.fspath(path)))
        return any(_fold(_plain(needle)) in text for needle in self.needles) or self._under(path) is not None

    def _under(self, path) -> tuple[str, list[str]] | None:
        """(variable, the parts of path below its folder) for a folder that covers path, or None."""
        parts = _parts(os.fspath(path))
        folded = [_fold(part) for part in parts]
        for folder, variable in self.folders:
            top = [_fold(part) for part in _parts(folder.rstrip("/"))]
            if folded[:len(top)] == top:
                return variable, [part for part in parts[len(top):] if part]
        return None

    def shown(self, path) -> str:
        """path as a message or a record may show it: $VARIABLE in place of a variable's folder.

        Each prefix of the text is read with ".." collapsed, for display only,
        so text that reaches the folder through a ".." shows the variable too;
        what follows the first prefix inside the folder is kept as written.
        """
        parts = _one_slash(os.fspath(path)).split("/")
        for end in range(1, len(parts) + 1):
            under = self._under(posixpath.normpath("/".join(parts[:end])))
            if under is not None:
                variable, rest = under
                return "/".join([f"${variable}", *rest, *parts[end:]])
        return os.fspath(path)

    def shown_text(self, text: str, home: str) -> str:
        """Free text, such as a child's stderr, or WITHHELD when it may name a variable's folder.

        A folder is matched with single slashes and "." segments dropped,
        without macOS's data-volume prefix (which also finds it inside text
        written with the prefix), and as a ~/ path under home, the child's
        HOME. Free text cannot be read as paths, so while any variable folder
        is protected, text holding a ".." next to a "/" is withheld too: it
        may reach a folder through it.
        """
        if not self.folders:
            return text
        folded = _fold(_one_slash(re.sub(r"(?<=/)\.(?=/)", "", text)))
        if re.search(r"/\.\.|\.\./", folded):
            return WITHHELD
        for folder, _ in self.folders:
            forms = [_plain(folder.rstrip("/")), _from_home(folder, home)]
            if any(form is not None and _fold(form) in folded for form in forms):
                return WITHHELD
        return text

    def shown_rule(self, rule: str) -> str:
        """rule as a message may show it: a variable folder's rule names the variable."""
        for folder, variable in self.folders:
            if rule == f"Read(/{folder}/**)":
                return f"Read(/${variable}/**)"
        return rule


def _from_home(folder: str, home: str) -> str | None:
    """folder as a ~/ path, or None when it is not home or under it."""
    top = _parts(home.rstrip("/"))
    parts = _parts(folder.rstrip("/"))
    if [_fold(part) for part in parts[:len(top)]] != [_fold(part) for part in top]:
        return None
    return "/".join(["~", *parts[len(top):]])


def _one_slash(text: str) -> str:
    return re.sub(r"/{2,}", "/", text)


def _fold(text: str) -> str:
    # Unicode's canonical caseless match: NFD, casefold, NFD again.
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


def _plain(text: str) -> str:
    """text with single slashes and without macOS's data-volume prefix."""
    return "/".join(_parts(text))


def _parts(text: str) -> list[str]:
    """text's parts, as written, without macOS's data-volume prefix."""
    parts = _one_slash(text).split("/")
    if sys.platform == "darwin" and parts[0] == "" and tuple(_fold(part) for part in parts[1:4]) == DATA_VOLUME:
        return ["", *parts[4:]]
    return parts


def _expand(value: str, home: str) -> str:
    if value == "~" or value.startswith("~/"):
        return home + value[1:]
    return value


def _read_toml(path: Path) -> dict:
    try:
        # A FIFO would hang the read.
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise ProtectedError(f"cannot read {path}: not a regular file")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProtectedError(f"cannot read {path}: {exc}") from exc
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ProtectedError(f"cannot parse {path}: {exc}") from exc


def _tables(document: dict, key: str, source: Path) -> list:
    listed = document.get(key, [])
    if not isinstance(listed, list):
        raise ProtectedError(f"{source}: `{key}` must be [[{key}]] tables")
    return listed


def _profiles(registry: Path, home: str) -> list[Path]:
    if not registry.exists() and not registry.is_symlink():
        return []
    folders = []
    for number, entry in enumerate(_tables(_read_toml(registry), "profile", registry), 1):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ProtectedError(f"{registry}: profile {number} has no path")
        folder = _expand(entry["path"], home)
        if not os.path.isabs(folder):
            raise ProtectedError(f"{registry}: profile {number} path {entry['path']!r} must be absolute or start with ~")
        folders.append(Path(folder))
    return folders


def _single_slashes(folder: str) -> str:
    # posixpath.normpath keeps a leading "//", which would make "Read(///...)".
    return "/" + posixpath.normpath(folder).lstrip("/") if folder.startswith("/") else posixpath.normpath(folder)


def _under_macos_alias(folder: str) -> bool:
    if sys.platform != "darwin" or not folder.startswith("/"):
        return False
    text = _single_slashes(folder).lower()
    return any(text == alias or text.startswith(alias + "/") for alias in MACOS_ALIASES)


def read_rule(folder: str, where: str, label: str | None = None) -> str:
    """Read(//<folder>/**) for an absolute folder, or Read(//**/<name>/**) for a relative one.

    label names the folder in an error in place of its text; a variable's
    value names the protected folder, so it is never repeated.
    """
    folder = folder.rstrip("/")
    parts = folder.split("/")
    if not folder or PATTERN_CHARS & set(folder) or folder.startswith("!") or "." in parts or ".." in parts:
        raise ProtectedError(f"{where}: {label or repr(folder)} cannot be written as a Read rule")
    folder = _single_slashes(folder)
    if folder.startswith("/"):
        return f"Read(/{folder}/**)"
    if "/" not in folder:
        # The guard matches a needle as a substring of the command; "*" matches
        # within one path segment, and a pattern that matches a folder also
        # matches the files under it.
        return f"Read(//**/*{folder}*)"
    return f"Read(//**/{folder}/**)"


def _entry(entry, source: Path, number: int, env: Mapping[str, str], home: str) -> list[tuple[str, object, str]]:
    """(kind, value, rule) for each part of one entry: a needle's text, or a folder's (text, variable)."""
    where = f"{source}: protected entry {number}"
    if not isinstance(entry, dict):
        raise ProtectedError(f"{where} must be a [[protected]] table")
    extra = set(entry) - PROTECTED_KEYS
    if extra:
        raise ProtectedError(f"{where} has unknown key {sorted(extra)[0]!r}; expected needle, variable, message")
    needle, variable = entry.get("needle"), entry.get("variable")
    if needle is None and variable is None:
        raise ProtectedError(f"{where} needs a needle or a variable")
    parts = []
    if needle is not None:
        if not isinstance(needle, str) or not needle.strip():
            raise ProtectedError(f"{where}: needle must be non-empty text, got {needle!r}")
        expanded = _expand(needle, home)
        if _under_macos_alias(expanded):
            raise ProtectedError(f"{where}: the needle names a folder under /tmp, /var or /etc, which macOS links "
                                 "to /private; write the /private path")
        parts.append(("needle", expanded, read_rule(expanded, where)))
    if variable is not None:
        if not isinstance(variable, str) or not VARIABLE_NAME.fullmatch(variable):
            raise ProtectedError(f"{where}: variable must be a shell variable name, got {variable!r}")
        value = env.get(variable)
        if not value:
            raise ProtectedError(f"{where}: {variable} is not set, so no Read rule can name its folder")
        folder = _expand(value, home)
        if not os.path.isabs(folder):
            raise ProtectedError(f"{where}: {variable} does not hold an absolute path")
        # The value is left out: it names the protected folder.
        if _under_macos_alias(folder):
            raise ProtectedError(f"{where}: {variable} names a folder under /tmp, /var or /etc, which macOS links "
                                 "to /private; set it to the /private path")
        rule = read_rule(folder, where, f"the folder {variable} holds")
        parts.append(("folder", (_single_slashes(folder.rstrip("/")), variable), rule))
    return parts


def protection(environ: Mapping[str, str] | None = None) -> Protection:
    """Every [[protected]] entry's rules, needles and folders, in order, without repeats.

    environ (default os.environ) supplies PDLC_REGISTRY, HOME and the entries'
    variables. No registry file means no profiles, as in the plugin.
    """
    env = os.environ if environ is None else environ
    home = env.get("HOME", "")
    registry = Path(_expand(env.get("PDLC_REGISTRY") or DEFAULT_REGISTRY, home))
    found: dict[str, list] = {"rule": [], "needle": [], "folder": []}
    for folder in _profiles(registry, home):
        workflow = folder / "workflow.toml"
        document = _read_toml(workflow)
        for number, entry in enumerate(_tables(document, "protected", workflow), 1):
            for kind, value, rule in _entry(entry, workflow, number, env, home):
                for key, item in (("rule", rule), (kind, value)):
                    if item not in found[key]:
                        found[key].append(item)
    return Protection(tuple(found["rule"]), tuple(found["needle"]), tuple(found["folder"]))


def deny_rules(environ: Mapping[str, str] | None = None) -> list[str]:
    """The Read deny rules for every [[protected]] entry, in order, without repeats."""
    return list(protection(environ).rules)
