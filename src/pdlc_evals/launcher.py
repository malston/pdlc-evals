"""The safe launcher: run the pdlc coordinator headless in one case root.

run_coordinator(case, config) is the task function the evals run. It starts

    <command> -p --agent pdlc:coordinator --model <model>
      --output-format stream-json --verbose
      --plugin-dir <case>/plugin --add-dir <case root>
      --permission-mode dontAsk
      --allowedTools "Edit(//<case root>/product/**)" "Edit(//<case root>/profile/**)"
        "Bash(wf-session busy *)" "Bash(wf-session tail *)" "Bash(echo *)"
      --disallowedTools "mcp__*" WebFetch WebSearch
      --strict-mcp-config --no-session-persistence
      --max-budget-usd <budget> --max-turns <turns> "go"

in the case's product/ folder, with an environment built from an allowlist,
after a pre-flight check that raises evalkit's FatalTaskError (no retry) when
any safety layer is missing. The check includes a copy of the Bash tool's
shell, since the user's rc file can put a real gh or rex back ahead of the
stand-ins. It saves the stream-json transcript and stderr
under <work>/transcripts/ and returns a plain dict describing the run.

Any command may start a paid run, so a config starts only with
PDLC_EVALS_LIVE=1 in the environment, unless the code marks it offline
(LaunchConfig(offline=True), which only the tests do). An offline config
refuses claude and claude-kit. While PDLC_EVALS_REFUSE_REAL_CLAUDE is set (the
test suite sets it), only offline configs run.
"""

from __future__ import annotations

import dataclasses
import json
import os
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Union
from xml.parsers.expat import ExpatError

from evalkit import FatalTaskError

from . import answers, provenance, standins
from .caseroot import (
    CaseRoot,
    CaseSpec,
    build_case_root,
    case_settings,
    git_env,
    product_status,
    remote_refs,
    walked_path,
)
from .protected import Protection, ProtectedError, protection
from .transcript import content_blocks, events

LIVE_VAR = "PDLC_EVALS_LIVE"
REFUSE_VAR = "PDLC_EVALS_REFUSE_REAL_CLAUDE"
REAL_CLAUDE = ("claude", "claude-kit")
# The model every run asks for, by its full name. This is the one place to change it.
MODEL = "claude-opus-5-6"
OPENING_MESSAGE = "go"
DANGEROUS_FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions")

# Passed through from the parent environment; LC_* too. Nothing else is.
KEEP_ENV = ("HOME", "USER", "LOGNAME", "LANG", "TERM", "SHELL", "CLAUDE_KITS_DIR")

# Characters that would change the meaning of the Edit(//<case root>/...) rules:
# gitignore pattern characters and the rule's own parentheses.
RULE_UNSAFE = set("*?[]\\()")

# Allow rules for the coordinator's status checks. The sandbox's auto-allow does not
# approve a check when its echo text holds an = (echo "exit=$?"), and dontAsk then denies it.
STATUS_CHECK_RULES = ("Bash(wf-session busy *)", "Bash(wf-session tail *)", "Bash(echo *)")

# The Bash tool's shell, as the tools reference describes it: "Claude Code
# starts a non-interactive shell, sources ~/.zshrc for Zsh or ~/.bashrc for
# Bash, and applies the aliases, functions, and shell options it captures".
SHELL_RC = {"zsh": ".zshrc", "bash": ".bashrc"}
# Sets k to the kind of name $n (alias, function, a command, ...) and p to the
# file a PATH search finds. "builtin" skips an rc-file function named whence or
# type; in bash a function named builtin would still win, so the user's own rc
# file is trusted that far.
SHELL_PROBE = {
    "zsh": 'k=$(builtin whence -w -- "$n" 2>/dev/null); k=${k##*: }; p=$(builtin whence -p -- "$n" 2>/dev/null)',
    "bash": 'k=$(builtin type -t -- "$n" 2>/dev/null); p=$(builtin type -P -- "$n" 2>/dev/null)',
}
# Run after the rc file. Non-interactive bash hides aliases from type -t
# unless expand_aliases is on, and the snapshot applies the aliases it captures.
SHELL_PRELUDE = {"zsh": "", "bash": "shopt -s expand_aliases"}
SHELL_MARKER = "pdlc-evals-shell"
# The model name on a message Claude Code wrote itself, such as an error's text.
# The docs do not list it.
SYNTHETIC_MODEL = "<synthetic>"
# The system/init fields that show the safety flags took effect (Agent SDK
# reference, SDKSystemMessage).
INIT_FIELDS = ("claude_code_version", "permissionMode", "tools", "mcp_servers", "plugins")
# "A working installation prints a version number such as `2.1.211 (Claude Code)`"
# (code.claude.com/docs/en/setup#verify-your-installation).
VERSION = re.compile(r"^(\d+\.\d+\.\d+[\w.+-]*) \(Claude Code\)", re.M)
VERSION_TIMEOUT_S = 30.0
# What a check says of a path the protected-path walk cannot reach, without its text.
UNREACHABLE = "a path a pdlc protected entry covers (or that loops or is missing)"
# Tool inputs that name a file or folder; Glob's pattern is a path too.
PATH_INPUTS = ("file_path", "path", "notebook_path")


@dataclass(frozen=True)
class LaunchConfig:
    """How to launch one coordinator run. from_env() reads the defaults for real runs."""

    work_dir: Path
    command: tuple[str, ...] = ("claude-kit", "addy")
    # The plugin checkout each case clones; needed only to build a CaseSpec.
    plugin_dir: Path | None = None
    # Any revision git accepts; None means plugin_dir's HEAD.
    plugin_commit: str | None = None
    model: str = MODEL
    budget_usd: float = 1.00
    max_turns: int = 30
    timeout_s: float = 600.0
    # After the timeout: SIGINT, this long to end the turn, then SIGKILL.
    grace_s: float = 20.0
    # Set only by code that runs a fake claude (the tests). An offline config
    # refuses claude and claude-kit; any other config needs PDLC_EVALS_LIVE=1.
    offline: bool = False
    # Clones of this repo; no trial may read the answers in them or in their worktrees.
    answer_clones: tuple[Path, ...] = ()
    # Other folders no trial may read, such as notes that hold grades.
    private_folders: tuple[Path, ...] = ()

    def __post_init__(self):
        if not self.command:
            raise ValueError("command must not be empty")
        if self.budget_usd <= 0:
            raise ValueError("budget_usd must be above 0")
        if self.max_turns < 1:
            raise ValueError("max_turns must be at least 1")
        if self.timeout_s <= 0 or self.grace_s < 0:
            raise ValueError("timeout_s must be above 0 and grace_s at least 0")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, **overrides) -> LaunchConfig:
        """The config for a real run, from PDLC_* variables, with overrides on top.

        Never offline: a config from the environment is a real run.
        """
        if "offline" in overrides:
            raise ValueError("from_env() makes real-run configs; build LaunchConfig(offline=True) directly")
        env = os.environ if environ is None else environ
        work = env.get("PDLC_EVALS_WORK_DIR")

        def folders(name: str) -> tuple[Path, ...]:
            return tuple(Path(folder).expanduser() for folder in env.get(name, "").split(os.pathsep) if folder)

        config = cls(
            # Outside this repo, whose work/ no trial may read. Absolute, since results name transcripts by it.
            work_dir=Path.cwd() / work if work else Path.home() / "pdlc-evals-work" / time.strftime("%Y%m%dT%H%M%S"),
            command=tuple(shlex.split(env.get("PDLC_EVALS_CLAUDE_CMD", "claude-kit addy"))),
            plugin_dir=Path(env["PDLC_PLUGIN_DIR"]) if env.get("PDLC_PLUGIN_DIR") else None,
            plugin_commit=env.get("PDLC_PLUGIN_COMMIT") or None,
            budget_usd=float(env.get("PDLC_EVALS_BUDGET_USD", "1.00")),
            answer_clones=(answers.REPO, *folders("PDLC_EVALS_OTHER_CLONES")),
            private_folders=folders("PDLC_EVALS_PRIVATE_FOLDERS"),
        )
        return dataclasses.replace(config, **overrides)


def live_allowed() -> bool:
    """Whether the environment lets a config that is not offline start a paid run."""
    return os.environ.get(LIVE_VAR) == "1"


def _which(name: str, path: str, guard: Protection) -> str | None:
    """What a PATH search for name finds, as shutil.which would, but walking each candidate first.

    shutil.which stats each candidate, following any link in it. Here the
    first executable file wins, and so does a candidate a protected entry
    covers, unlooked at, since the shell would try it; callers walk what
    this returns and refuse a path the walk cannot reach. A relative
    candidate is joined to the working folder but not collapsed, so the walk
    meets any link before a "..".
    """
    folders = [""] if os.sep in name else [folder for folder in path.split(os.pathsep) if folder]
    for folder in folders:
        candidate = os.path.join(folder, name)
        real, covered = provenance.walk(Path(os.getcwd()) / candidate, guard)
        if covered or (real is not None and real.is_file() and os.access(real, os.X_OK)):
            return candidate
    return None


def _reachable(found: str, guard: Protection, cwd: str | None = None) -> Path | None:
    """found's link-free path, or None when the protected-path walk cannot reach it."""
    return provenance.link_free(Path(os.path.join(cwd or os.getcwd(), found)), guard)


def _holds_rex(folder: Path, guard: Protection) -> bool:
    """Whether folder holds an executable rex; walked_path has already dropped a rex the walk may not look at."""
    real = provenance.link_free(folder / "rex", guard)
    return real is not None and real.is_file() and os.access(real, os.X_OK)


def claude_path(guard: Protection) -> list[str]:
    """The walked PATH (caseroot.walked_path) without any folder that holds a real rex.

    No PATH search over it enters a protected folder.
    """
    return [folder for folder in walked_path(guard) if not _holds_rex(Path(folder), guard)]


def _allowed_env(path: list[str], guard: Protection) -> dict[str, str]:
    """An allowlist of the parent's environment, with PATH set to path.

    A protected entry's variable is never passed, even with a name the
    allowlist keeps (LC_NOTES, say), since its value names the folder.
    """
    hidden = {variable for _, variable in guard.folders}
    env = {name: value for name, value in os.environ.items()
           if (name in KEEP_ENV or name.startswith("LC_")) and name not in hidden}
    env["PATH"] = os.pathsep.join(path)
    return env


def build_env(case: CaseRoot, guard: Protection) -> dict[str, str]:
    """The environment for claude: an allowlist of the parent's, plus the case's own.

    PATH is the stand-ins first, then claude_path, so no PATH search here,
    in claude or in the shell check enters a protected folder.
    """
    folders = claude_path(guard)
    env = _allowed_env([str(case.bin), *folders], guard)
    # walked_path has dropped every folder whose claude the walk cannot reach,
    # so what this finds is reachable.
    claude = _which("claude", os.pathsep.join(folders), guard)
    if claude:
        # Absolute, since walked_path keeps no relative entry; collapsing a ".."
        # as text would name a different file when the part before it is a link.
        env["CLAUDE_BIN"] = claude
    env.update(_case_vars(case))
    return env


def _case_vars(case: CaseRoot) -> dict[str, str]:
    """The variables that point claude, git and gh at the case root."""
    return dict(
        PDLC_REGISTRY=str(case.registry),
        PDLC_HOME=str(case.pdlc_home),
        TMPDIR=str(case.tmp),
        GH_CONFIG_DIR=str(case.gh_config),
        GIT_CONFIG_GLOBAL=str(case.gitconfig),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        # Read by a shell, so quoted.
        GIT_SSH_COMMAND=shlex.quote(str(case.bin / "ssh")),
        GH_PROMPT_DISABLED="1",
        CLAUDE_ENV_FILE=str(case.env_file),
    )


def edit_rules(case: CaseRoot) -> list[str]:
    """The allow rules for edits: the product (handoff.md) and the profile (the decision log)."""
    return [f"Edit(/{case.product}/**)", f"Edit(/{case.profile}/**)"]


def build_command(case: CaseRoot, config: LaunchConfig) -> list[str]:
    return [
        *config.command,
        "-p", "--agent", "pdlc:coordinator", "--model", config.model, "--output-format", "stream-json", "--verbose",
        "--plugin-dir", str(case.plugin), "--add-dir", str(case.root),
        # dontAsk denies edits without an allow rule; restart step 5 edits handoff.md
        # and the decision log. Edit rules cover every built-in tool that edits files,
        # and // starts an absolute path. Protected paths (.claude/, .git/, the plugin
        # clone) stay denied whatever the rule says, and the case settings deny
        # edits to bin/ and claude-env.sh.
        "--permission-mode", "dontAsk", "--allowedTools", *edit_rules(case), *STATUS_CHECK_RULES,
        "--disallowedTools", "mcp__*", "WebFetch", "WebSearch",
        "--strict-mcp-config", "--no-session-persistence",
        "--max-budget-usd", f"{config.budget_usd:.2f}", "--max-turns", str(config.max_turns),
        OPENING_MESSAGE,
    ]


def _names(token: str, env: Mapping[str, str], guard: Protection) -> set[str]:
    """The names a command token could run as: as written, as found on PATH, and its real file.

    The real file comes from the protected-path walk; a path it cannot reach
    adds no name, and the pre-flight refuses it.
    """
    names = {os.path.basename(token)}
    found = _which(token, env["PATH"], guard)
    if found:
        names.add(os.path.basename(found))
        real = _reachable(found, guard)
        if real is not None:
            names.add(real.name)
    return names


@dataclass(frozen=True)
class Kit:
    """One claude-kit kit, as "claude-kit kits" lists it."""

    name: str
    config_dir: Path
    args: tuple[str, ...]


def _kit(claude_kit: str, kit: str, env: Mapping[str, str], guard: Protection, failures: list[str]) -> Kit | None:
    """The kit's config dir and extra claude args, read from "claude-kit kits"."""
    try:
        done = subprocess.run(
            [claude_kit, "kits"], capture_output=True, text=True, env=dict(env), stdin=subprocess.DEVNULL, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        failures.append(f"cannot run {claude_kit} kits to check kit {kit}: {exc}")
        return None
    if done.returncode != 0:
        stderr = guard.shown_text(done.stderr.strip(), env.get("HOME", "/"))
        failures.append(f"{claude_kit} kits failed (exit {done.returncode}): {stderr}")
        return None
    for line in done.stdout.splitlines():
        fields = line.split("\t")
        if fields[0] == kit and len(fields) > 1:
            folder = fields[1]
            if folder.startswith("~/"):
                folder = env.get("HOME", "/") + folder[1:]
            return Kit(kit, Path(folder), tuple(fields[2].split()) if len(fields) > 2 else ())
    failures.append(f"kit {kit} is not listed by claude-kit kits, so its args cannot be checked")
    return None


def _kits(config: LaunchConfig, env: Mapping[str, str], guard: Protection, failures: list[str]) -> list[Kit]:
    """Every kit the command starts claude-kit with; a lookup that fails adds a failure."""
    found = []
    for index, token in enumerate(config.command):
        if "claude-kit" in _names(token, env, guard):
            if index + 1 >= len(config.command):
                failures.append("claude-kit is given no kit")
                continue
            path = _which(token, env["PATH"], guard)
            if path and _reachable(path, guard) is None:
                failures.append(f"{token} on the PATH for claude is {UNREACHABLE}")
                continue
            kit = _kit(path or token, config.command[index + 1], env, guard, failures)
            if kit is not None:
                found.append(kit)
    return found


def kit_name(command: tuple[str, ...], env: Mapping[str, str], guard: Protection) -> str | None:
    """The kit the command gives claude-kit, or None."""
    for index, token in enumerate(command[:-1]):
        if "claude-kit" in _names(token, env, guard):
            return command[index + 1]
    return None


def _config_dir(kits: list[Kit], env: Mapping[str, str]) -> Path:
    # build_env drops CLAUDE_CONFIG_DIR, so without a kit claude uses ~/.claude.
    folder = kits[0].config_dir if kits else Path(env.get("HOME", "/")) / ".claude"
    # Not resolved: resolving looks up every part, and a link into a protected
    # folder would be followed. Not collapsed either: abspath drops "x/.." as
    # text, and the walk must meet x when it is a link. The walk judges it.
    return Path(os.getcwd()) / folder


def _excludes_config_dir(config_dir: Path, guard: Protection) -> Path:
    """The config dir as claudeMdExcludes compares it: link-free, like the case's own paths.

    A covered or missing config dir keeps its text; the comparison reads only text.
    """
    return provenance.link_free(config_dir, guard) or config_dir


def run_config_dir(config: LaunchConfig, env: Mapping[str, str], guard: Protection, failures: list[str]) -> Path:
    """The config dir claude runs with: the kit's, or ~/.claude."""
    return _config_dir(_kits(config, env, guard, failures), env)


def _protection(case_id: str) -> Protection:
    """The user's protected folders, from the real registry (this process's PDLC_REGISTRY).

    Raises FatalTaskError when they cannot be read: every later step that
    touches the disk is judged by them, and one bad entry must not drop the
    others while the pre-flight walks the config dir and sources the rc file.
    """
    try:
        return provenance.with_real_locations(protection(os.environ))
    except ProtectedError as exc:
        raise FatalTaskError(f"case {case_id}: cannot read the user's pdlc protected folders: {exc}\n"
                             "Nothing was checked, and claude was not started.") from exc


def _hide_answers(guard: Protection, config: LaunchConfig, case_id: str) -> Protection:
    """guard with a deny rule for each answer folder, private folder and earlier run.

    Raises FatalTaskError when a trial would run inside an answer folder or a private one.
    """
    work = Path(config.work_dir).resolve()
    try:
        folders = [*answers.answer_folders(config.answer_clones, guard), *answers.private_folders(config.private_folders, guard)]
        rules = answers.deny_rules([*folders, *answers.earlier_runs(work, guard)])
    except ValueError as exc:
        raise FatalTaskError(f"case {case_id}: {exc}") from exc
    for folder in folders:
        if work.is_relative_to(folder):
            raise FatalTaskError(f"case {case_id}: the work folder {work} is inside {folder}, which no trial may read; "
                                 "set PDLC_EVALS_WORK_DIR to a folder outside it and outside every clone of this repo")
    return dataclasses.replace(guard, rules=(*guard.rules, *rules))


def _check_command(config: LaunchConfig, argv: list[str], env: Mapping[str, str], kits: list[Kit],
                   guard: Protection, failures: list[str]) -> None:
    if _which(config.command[0], env["PATH"], guard) is None:
        failures.append(f"cannot find {config.command[0]} on the PATH for claude")
    # A later token can be run by a PATH search too (env mytool, for one), so
    # every token that finds a path the walk cannot reach is refused.
    for token in config.command:
        found = _which(token, env["PATH"], guard)
        if found is not None and _reachable(found, guard) is None:
            failures.append(f"{token} on the PATH for claude is {UNREACHABLE}")

    # Any command can start a paid run (env -S, npx, sh -c, a renamed binary), so
    # every config that is not offline needs the live flag. Names are matched
    # only to keep offline configs off the real binaries.
    real = sorted({name for token in config.command for name in _names(token, env, guard)} & set(REAL_CLAUDE))
    for name in real:
        if config.offline:
            failures.append(f"refusing to start {name}: this config is offline")
        if os.environ.get(REFUSE_VAR):
            failures.append(f"refusing to start {name}: {REFUSE_VAR} is set (the test suite sets it)")
    if not config.offline:
        if os.environ.get(REFUSE_VAR):
            failures.append(f"refusing a config that is not offline: {REFUSE_VAR} is set (the test suite sets it)")
        if not live_allowed():
            failures.append(f"a config that is not offline may start a paid run; set {LIVE_VAR}=1 to allow it")

    def skips_permissions(token: str) -> bool:
        return token.split("=", 1)[0] in DANGEROUS_FLAGS or "bypassPermissions" in token

    for token in argv:
        if skips_permissions(token):
            failures.append(f"the command has {token!r}, which skips permission checks")
    tokens = list(argv)
    for kit in kits:
        for flag in kit.args:
            if skips_permissions(flag):
                failures.append(f"kit {kit.name} adds {flag}, which skips permission checks")
        tokens += kit.args
    modes = [t for t in tokens if t == "--permission-mode" or t.startswith("--permission-mode=")]
    if len(modes) > 1:
        failures.append("the command has a second --permission-mode; only the launcher's dontAsk may set it")


def _differing_keys(found, expected: dict) -> list[str]:
    """The top-level keys whose values differ, or all of expected's when found is not an object."""
    if not isinstance(found, dict):
        return sorted(expected)

    def same(key: str) -> bool:
        # json.dumps tells 1 from true, which == does not.
        return json.dumps(found.get(key), sort_keys=True) == json.dumps(expected.get(key), sort_keys=True)

    return sorted(key for key in {*found, *expected} if not same(key))


def _check_case(case: CaseRoot, env: Mapping[str, str], guard: Protection, config_dir: Path,
                failures: list[str]) -> None:
    rules = list(guard.rules)
    for name in standins.NAMES:
        stand_in = case.bin / name
        found = _which(name, env["PATH"], guard)
        real = _reachable(found, guard) if found else None
        if found and real is None:
            failures.append(f"{name} resolves to {UNREACHABLE} on the PATH for claude, not the stand-in {stand_in}")
        elif real is None or real != provenance.link_free(stand_in, guard):
            failures.append(f"{name} resolves to {found or 'nothing'} on the PATH for claude, not the stand-in {stand_in}")

    try:
        settings = json.loads(case.sandbox_settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        failures.append(f"sandbox settings {case.sandbox_settings} are missing")
    except (OSError, ValueError) as exc:
        failures.append(f"cannot read sandbox settings {case.sandbox_settings}: {exc}")
    else:
        denied = settings.get("permissions", {}).get("deny", []) if isinstance(settings, dict) else []
        denied = denied if isinstance(denied, list) else []
        for rule in rules:
            if rule not in denied:
                failures.append(f"{case.sandbox_settings} lacks the deny rule {guard.shown_rule(rule)} "
                                "for a folder no trial may read")
        # Only the keys are named: the values hold the deny rules, and so the variables' values.
        keys = _differing_keys(settings, case_settings(case, rules, _excludes_config_dir(config_dir, guard)))
        if keys:
            failures.append(f"{case.sandbox_settings} differs from the settings pdlc-evals writes, in: {', '.join(keys)}")

    done = subprocess.run(
        # --git-dir: without its own .git, git -C would find an enclosing repo's remotes.
        ["git", f"--git-dir={case.plugin / '.git'}", "remote"],
        capture_output=True, text=True, env=git_env(case.gitconfig, guard),
    )
    if done.returncode != 0:
        failures.append(f"cannot check the plugin clone {case.plugin}: {done.stderr.strip()}")
    elif done.stdout.strip():
        failures.append(f"the plugin clone {case.plugin} has a remote ({done.stdout.split()[0]})")


def _check_needle_rules(rules, failures: list[str]) -> None:
    """Refuse a needle rule where the sandbox cannot apply it.

    The settings reference, for Linux and WSL2: "`/**/*.pem` in `denyRead`
    covers nothing, so it blocks no reads". The rule still stops the Read
    tool, but with the case registry hiding the real guard nothing would
    stop sandboxed Bash, so the pre-flight fails closed off macOS.
    """
    if sys.platform == "darwin":
        return
    for rule in rules:
        if rule.startswith("Read(//**/"):
            failures.append(f"the deny rule {rule} does not stop sandboxed Bash on {sys.platform}, where a sandbox "
                            "read path takes a wildcard only after its first directory name")


def _env_names(path: Path, real: Path, failures: list[str]) -> list[str]:
    """The names in path's env block, never the values; a problem goes in failures.

    real is path's link-free form from provenance.settings_files(), the one
    to open, so no link the protected-path walk has not judged is followed.
    """
    try:
        with provenance.open_link_free(real) as handle:
            settings = plistlib.load(handle) if path.suffix == ".plist" else json.load(handle)
    except (OSError, ValueError, ExpatError) as exc:
        failures.append(f"cannot read {path} to check its env names: {exc}")
        return []
    names = settings.get("env", {}) if isinstance(settings, dict) else {}
    if not isinstance(names, dict):
        failures.append(f"{path}: env is not an object, so its names cannot be checked")
        return []
    return list(names)


def _check_settings_env(case: CaseRoot, config_dir: Path, guard: Protection, failures: list[str]) -> None:
    """Refuse a settings env block that sets a variable the launcher sets.

    A settings env value "overwrites the same variable exported in your shell"
    (settings reference), and the managed-settings docs say env is "merged per
    variable across the admin sources", so any of them could undo the case
    environment. Server-managed settings are checked only through their cached
    copy, so a policy not yet fetched to this machine cannot be checked.
    """
    guarded = {"PATH", "SHELL", "CLAUDE_BIN", *_case_vars(case)}
    found, covered = provenance.settings_files(case.product, config_dir, guard)
    for path in covered:
        failures.append(f"{guard.shown(path)} is covered by a pdlc protected entry, so its env names cannot be checked")
    for path, real in found.items():
        for name in sorted(set(_env_names(path, real, failures)) & guarded):
            failures.append(f"{path} sets {name} in env, which would override the case environment")


def _check_shell(case: CaseRoot, env: Mapping[str, str], guard: Protection, failures: list[str]) -> None:
    """Copy the Bash tool's shell: source the user's rc file, then the env file.

    After that, each stand-in must resolve to <case>/bin, and none of them, nor
    git, may be an alias or function. Claude Code's docs do not say whether it
    runs the env file after the snapshot; this check assumes it does, and a paid
    run with zsh on macOS bore it out: the stand-in answered gh, not the real one.
    """
    if not case.env_file.is_file():
        failures.append(f"the env file {case.env_file} is missing")
        return
    shell_path = env.get("SHELL", "")
    shell = os.path.basename(shell_path)
    if shell not in SHELL_RC:
        failures.append(f"cannot check the Bash tool's shell for SHELL={shell_path or '(unset)'}; only zsh and bash are supported")
        return
    names = [*standins.NAMES, "git"]
    script = "\n".join([
        f'if [ -f "$HOME/{SHELL_RC[shell]}" ]; then . "$HOME/{SHELL_RC[shell]}"; fi',
        "set +eu",
        SHELL_PRELUDE[shell],
        f". {shlex.quote(str(case.env_file))}",
        f"for n in {' '.join(names)}; do",
        f"  {SHELL_PROBE[shell]}",
        f"  builtin printf '{SHELL_MARKER}\\t%s\\t%s\\t%s\\n' \"$n\" \"$k\" \"$p\"",
        "done",
    ])
    try:
        done = subprocess.run(
            [shell_path, "-c", script], cwd=case.product, env=dict(env), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        failures.append(f"cannot run the Bash tool's shell ({shell}) to check it: {exc}")
        return
    seen = {}
    for line in done.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) == 4 and fields[0] == SHELL_MARKER:
            seen[fields[1]] = (fields[2], fields[3])
    where = f"the Bash tool's shell ({shell})"
    # Judged whole before it is cut, so no cut leaves part of a folder's text.
    stderr = guard.shown_text(done.stderr.strip(), env.get("HOME", "/"))
    for name in names:
        if name not in seen:
            failures.append(f"{where} did not report {name}: {stderr[-300:]}")
            continue
        kind, path = seen[name]
        # whence -w says "reserved" for a keyword; a builtin can be loaded under
        # any name with bash's enable -f, and the path probes skip builtins.
        if kind in ("alias", "function", "builtin", "keyword", "reserved"):
            kind = "reserved word" if kind == "reserved" else kind
            failures.append(f"{name} is a shell {kind} in {where}, after ~/{SHELL_RC[shell]} and the env file")
        elif name != "git":
            stand_in = case.bin / name
            # whence -p and type -P report a hashed command's hashed path, so
            # the path decides. The protected-path walk follows it, so a path
            # into a protected folder is refused unlooked, and not repeated.
            real = _reachable(path, guard, str(case.product)) if path else None
            if path and real is None:
                failures.append(f"in {where}, {name} resolves to {UNREACHABLE}, not the stand-in {stand_in}")
            elif real is None or real != provenance.link_free(stand_in, guard):
                failures.append(f"in {where}, {name} resolves to {path or kind or 'nothing'}, not the stand-in {stand_in}")


def preflight(case: CaseRoot, config: LaunchConfig, argv: list[str], env: Mapping[str, str],
              guard: Protection) -> list[Kit]:
    """Raise FatalTaskError naming every safety layer that is missing.

    guard is the user's protection. Returns the kits that the command names.
    """
    failures: list[str] = []
    kits = _kits(config, env, guard, failures)
    _check_command(config, argv, env, kits, guard, failures)
    config_dir = _config_dir(kits, env)
    _check_needle_rules(guard.rules, failures)
    _check_case(case, env, guard, config_dir, failures)
    _check_settings_env(case, config_dir, guard, failures)
    _check_shell(case, env, guard, failures)
    if RULE_UNSAFE & set(str(case.root)):
        failures.append(f"the case root {case.root} cannot be written as an Edit rule; move the work folder")
    if failures:
        # The kit lookup and the command check can each refuse the same token; say it once.
        raise FatalTaskError(f"pre-flight failed for case {case.id}, so claude was not started:\n"
                             + "\n".join(f"- {f}" for f in dict.fromkeys(failures)))
    return kits


def _signal_group(pgid: int, signum: int) -> None:
    try:
        os.killpg(pgid, signum)
    except ProcessLookupError:
        pass  # the group is already gone


def _run(argv: list[str], cwd: Path, env: dict[str, str], transcript: Path, stderr: Path,
         config: LaunchConfig) -> tuple[int, bool]:
    """Run argv in its own process group; returns (exit code, timed out).

    On timeout: SIGINT to the group (claude ends the turn), then after the
    grace period SIGKILL. Whatever is left of the group is killed when the
    run ends or an exception leaves this function. When this process itself
    is killed or exits first, nothing kills the group or enforces the
    timeout, so the paid process can outlive it.
    """
    with open(transcript, "wb") as out, open(stderr, "wb") as err:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True
        )
        timed_out = False
        try:
            try:
                proc.wait(timeout=config.timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                _signal_group(proc.pid, signal.SIGINT)
                try:
                    proc.wait(timeout=config.grace_s)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            _signal_group(proc.pid, signal.SIGKILL)
            proc.wait()
    return proc.returncode, timed_out


def _plugin_output(event: dict) -> bool:
    """True for output from the plugin's print_rules.py, whose every line starts with "pdlc: "."""
    for key in ("stdout", "output"):
        text = event.get(key)
        if isinstance(text, str) and text.startswith("pdlc: "):
            return True
    return False


def parse_stream(transcript: Path) -> dict:
    """What a stream-json transcript says about how the run ended.

    Lines that are not JSON objects are skipped. The last result event wins,
    since a task notification can start another turn after a result.
    """
    result = None
    init = None
    hooks = []
    answer_models: list[str] = []
    for event in events(transcript):
        if event.get("type") == "result":
            result = event
        elif (event.get("type"), event.get("subtype")) == ("system", "init") and init is None:
            init = event
        elif (event.get("type"), event.get("subtype"), event.get("hook_event")) == (
            "system", "hook_response", "SessionStart",
        ):
            hooks.append(event)
        elif event.get("type") == "assistant" and not event.get("parent_tool_use_id"):
            message = event.get("message")
            model = message.get("model") if isinstance(message, dict) else None
            if isinstance(model, str) and model not in (SYNTHETIC_MODEL, *answer_models):
                answer_models.append(model)
    result = result or {}
    return {
        "ended": result.get("subtype", "unknown") if result else "no result",
        "result_text": result.get("result"),
        "total_cost_usd": result.get("total_cost_usd"),
        "num_turns": result.get("num_turns"),
        "permission_denials": result.get("permission_denials", []),
        # True on a success result too, when a failed API request ended the run.
        "is_error": bool(result.get("is_error")),
        "plugin_session_start_hook": any(_plugin_output(hook) for hook in hooks),
        # How many SessionStart hooks reported, the plugin's or not.
        "session_start_hooks": len(hooks),
        # The main session's, from the first system/init event.
        "model": init.get("model") if init else None,
        # Each model that answered in the main session, once, in order. A subagent may run on another.
        "answer_models": answer_models,
        "init": {field: init.get(field) for field in INIT_FIELDS} if init else None,
    }


def init_flags(init: dict | None, case: CaseRoot) -> list[str]:
    """What the init event says did not take: the permission mode, MCP servers, the plugin clone."""
    if init is None:
        return ["no system/init event"]
    flags = []
    if init.get("permissionMode") != "dontAsk":
        flags.append(f"permissionMode is {init.get('permissionMode')!r}, not dontAsk")
    servers = init.get("mcp_servers") or []
    if servers:
        names = ", ".join(str(s.get("name")) if isinstance(s, dict) else str(s) for s in servers)
        flags.append(f"MCP servers are loaded: {names}")
    plugins = [p for p in init.get("plugins") or [] if isinstance(p, dict) and p.get("name") == "pdlc"]
    if not plugins:
        flags.append("the pdlc plugin did not load")
    for plugin in plugins:
        # The reported path is compared as text: resolving it would stat a path
        # the transcript chose. The case's own path is safe to resolve.
        if os.path.normpath(str(plugin.get("path"))) != str(case.plugin.resolve()):
            flags.append(f"the pdlc plugin loaded from {plugin.get('path')}")
    return flags


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def outside_case_root(transcript: Path, root: Path, cwd: Path, home: str) -> list[dict]:
    """Every tool call with a path input outside root, in order, once each.

    Relative paths resolve against cwd (a Glob pattern against its path), and
    ~ against home. Bash commands are not parsed. The result is a flag for a
    reviewer, never a failure: what the agent reads goes only to the model.
    """
    flags = []
    for event in events(transcript):
        if event.get("type") != "assistant":
            continue
        for block in content_blocks(event):
            if block.get("type") != "tool_use":
                continue
            tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
            keys = [*PATH_INPUTS, "pattern"] if block.get("name") == "Glob" else PATH_INPUTS
            for key in keys:
                value = tool_input.get(key)
                if not isinstance(value, str) or not value:
                    continue
                base = str(cwd)
                if key == "pattern" and isinstance(tool_input.get("path"), str):
                    base = os.path.join(base, tool_input["path"])
                expanded = home + value[1:] if value == "~" or value.startswith("~/") else value
                if not _inside(os.path.normpath(os.path.join(base, expanded)), str(root)):
                    flags.append({"tool": block.get("name"), "tool_use_id": block.get("id"), "input": key, "path": value})
                    break
    return flags


def _build(spec: CaseSpec, config: LaunchConfig, guard: Protection) -> CaseRoot:
    if config.plugin_dir is None:
        raise FatalTaskError(f"case {spec.id}: set PDLC_PLUGIN_DIR (or plugin_dir) to the plugin checkout to clone")
    commit = config.plugin_commit or "HEAD"
    failures: list[str] = []
    # claude-kit is looked up as the pre-flight will, without the stand-ins,
    # which the case root does not hold yet. The pre-flight checks the
    # settings again with the case's own environment.
    env = _allowed_env(claude_path(guard), guard)
    config_dir = _excludes_config_dir(run_config_dir(config, env, guard, failures), guard)
    if failures:
        raise FatalTaskError(f"case {spec.id}: cannot build the case root:\n" + "\n".join(f"- {f}" for f in failures))
    try:
        return build_case_root(spec, Path(config.work_dir) / "cases", config.plugin_dir, commit,
                               guard=guard, user_config_dir=config_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        raise FatalTaskError(f"case {spec.id}: cannot build the case root: {exc}") from exc


def _or_error(read, *args):
    """read(*args), or its error as text: the agent can damage a repo, and that must not lose the run."""
    try:
        return read(*args)
    except (OSError, RuntimeError, ValueError) as exc:
        return f"error: {exc}"


@dataclass(frozen=True)
class _Launch:
    """A case root that passed the pre-flight, with what starting claude in it needs."""

    case: CaseRoot
    guard: Protection
    env: dict[str, str]
    argv: list[str]
    kits: list[Kit]


def _prepare(case: Union[CaseSpec, CaseRoot], config: LaunchConfig) -> _Launch:
    """Build the case root if needed and run the pre-flight. Raises FatalTaskError; starts no claude."""
    guard = _hide_answers(_protection(case.id), config, case.id)
    if isinstance(case, CaseSpec):
        case = _build(case, config, guard)
    env = build_env(case, guard)
    argv = build_command(case, config)
    return _Launch(case, guard, env, argv, preflight(case, config, argv, env, guard))


# A case root with nothing in it but what every case has.
SETUP_SPEC = CaseSpec(id="setup-check", profile_files={})


@dataclass(frozen=True)
class Setup:
    """What check_setup() finds out for the whole run. The files are {path: hash}, without the case's own."""

    plugin_commit: str
    claude_version: str
    kits: list[Kit]
    instructions: dict[str, str]
    settings: dict[str, str]


def _claude_version(launch: _Launch, config: LaunchConfig) -> str:
    """The version the run's own command reports, started as a trial is. No message here holds a path or a name."""
    out = launch.case.tmp / "version.txt"
    argv = [_which(config.command[0], launch.env["PATH"], launch.guard), *config.command[1:], "--version"]
    try:
        exit_code, timed_out = _run(argv, launch.case.product, launch.env, out, out.with_suffix(".stderr.txt"),
                                    dataclasses.replace(config, timeout_s=VERSION_TIMEOUT_S, grace_s=0.0))
        why = f"no answer in {VERSION_TIMEOUT_S:g} seconds" if timed_out else f"exit code {exit_code}"
    except OSError as exc:
        exit_code, why = None, exc.strerror
    found = VERSION.search(out.read_text(encoding="utf-8", errors="replace"))
    if exit_code != 0 or not found:
        raise FatalTaskError("the command that starts claude gave no Claude Code version for --version "
                             f"({why}); run it yourself to see why")
    return found.group(1)


def check_setup(config: LaunchConfig) -> Setup:
    """What every case shares. Raises FatalTaskError when it is broken.

    Runs the pre-flight every case runs, on a throwaway case root in the work
    folder: the command and kit, the shell, the settings env, the protected
    folders and the plugin checkout. Then asks the command for its version.
    """
    work = Path(config.work_dir)
    try:
        work.mkdir(parents=True, exist_ok=True)
        folder = tempfile.TemporaryDirectory(prefix="setup-check-", dir=work)
    except OSError as exc:
        raise FatalTaskError(f"cannot use the work folder {work}: {exc}") from exc
    with folder as name:
        launch = _prepare(SETUP_SPEC, dataclasses.replace(config, work_dir=Path(name)))
        # Before the files are hashed: the first start of a kit links its new files into the config dir.
        version = _claude_version(launch, config)
        outside = provenance.outside_files(_config_dir(launch.kits, launch.env), launch.env.get("HOME", "/"), launch.guard)
        return Setup(launch.case.plugin_commit, version, launch.kits, *outside)


def run_coordinator(case: Union[CaseSpec, CaseRoot], config: LaunchConfig | None = None) -> dict:
    """Run the coordinator once in a case root and describe the run.

    case is a built CaseRoot or a CaseSpec to build under <work>/cases/.
    config defaults to LaunchConfig.from_env().
    """
    config = config or LaunchConfig.from_env()
    launch = _prepare(case, config)
    case, guard, env, argv = launch.case, launch.guard, launch.env, launch.argv
    loaded = provenance.loaded_files(case.product, _config_dir(launch.kits, env), env.get("HOME", "/"), provenance.SYSTEM_DIR, guard)

    transcripts = Path(config.work_dir) / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    transcript = transcripts / f"{case.id}.jsonl"
    stderr = transcripts / f"{case.id}.stderr.txt"
    executable = _which(argv[0], env["PATH"], guard)
    started = time.monotonic()
    exit_code, timed_out = _run([executable, *argv[1:]], case.product, env, transcript, stderr, config)
    duration = time.monotonic() - started

    parsed = parse_stream(transcript)
    if timed_out:
        parsed["ended"] = "timeout"
    return {
        "case_id": case.id,
        "case_root": str(case.root),
        "transcript": str(transcript),
        "calls_log": str(case.calls_log),
        "exit_code": exit_code,
        **parsed,
        "plugin_commit": case.plugin_commit,
        "plugin_commit_short": case.plugin_commit_short,
        "older_plugin_commit_short": case.older_plugin_commit_short,
        "agents_commits": [dict(commit) for commit in case.agents_commits],
        "files_before": dict(case.files_before),
        "duration_s": round(duration, 3),
        "remote_refs_before": dict(case.remote_refs),
        "remote_refs_after": _or_error(remote_refs, case.remote, guard),
        "product_status_before": case.product_status,
        "product_status_after": _or_error(product_status, case.product, guard, case.git_config),
        "kit": kit_name(config.command, env, guard),
        "loaded_files_sha256": loaded,
        "outside_case_root": outside_case_root(transcript, case.root, case.product, env.get("HOME", "/")),
        "init_flags": init_flags(parsed["init"], case),
    }
