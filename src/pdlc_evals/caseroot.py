"""The case-root builder: the general part of every fixture.

A case root is a fresh folder that holds everything one headless run may
touch:

    <case root>/
      product/        a git repo whose origin is remote.git, main pushed;
                      .claude/settings.local.json turns the Bash sandbox on
                      and auto memory off, denies reads of the user's
                      protected folders, and excludes the memory files of
                      every folder above
      remote.git/     a local bare repo, so a push is visible and harmless
      profile/        the pdlc profile (workflow.toml, rules, decision log)
      registry.toml   lists profile/ with roots = [product/]
      plugin/         a throwaway clone of the plugin, at one commit, no remote
      bin/            the stand-ins (rex, wf-session, wf-check, gh, ssh)
      standins/       canned.json and calls.jsonl
      claude-env.sh   the CLAUDE_ENV_FILE script: puts bin/ back first on PATH
      gh-config/, gitconfig, tmp/, pdlc-home/   home-like scratch for the run

The caller (a fixture in cases/) passes the files as text. In that text these
placeholders are replaced with this case's values, known only once the folder
exists:

    {{case_root}} {{product}} {{profile}} {{plugin}} {{remote}}   paths
    {{plugin_commit}}             the plugin clone's HEAD, in full
    {{plugin_commit_short}}       the same as git rev-parse --short prints it,
                                  the form the coordinator records
    {{older_plugin_commit_short}} the parent of the newest commit that touches
                                  agents/, so a handoff that records it is stale
    {{days_ago:N}}                the date N days before the build, N from 1 to 7
    {{branch_head}}               the task branch's newest commit, in full
                                  (canned output only)
    {{branch_diff}}               git diff from main to that commit, which
                                  gh pr diff prints (canned output only)

Every path is resolved (on macOS /var is /private/var), because the plugin's
pdlc_profile resolves registry roots before matching them.

Claude Code denies writes to protected paths such as .claude/ under dontAsk,
even with an allow rule, so state files the coordinator must edit (handoff.md)
belong in a state folder outside .claude/.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from . import provenance, standins
from .protected import Protection

# The fixed part of product/.claude/settings.local.json; case_settings() adds
# the rest, and the launcher's pre-flight requires the file to match it
# exactly. Key names are from code.claude.com/docs/en/settings-reference.
BASE_SETTINGS = {
    "sandbox": {
        "enabled": True,
        # Exit at startup rather than run Bash unsandboxed.
        "failIfUnavailable": True,
        # Ignore dangerouslyDisableSandbox retries.
        "allowUnsandboxedCommands": False,
        "autoAllowBashIfSandboxed": True,
        "network": {
            "allowedDomains": [],
            # The default is already false; set here so a user-level true is
            # overridden, because Rex listens on a local socket.
            "allowAllUnixSockets": False,
        },
    },
    # Runs leave no auto-memory folders under the kit's projects folder.
    "autoMemoryEnabled": False,
}

# The memory files Claude Code loads from the folders above the working
# folder. AGENTS.md loads only where no CLAUDE.md does, so it is listed too.
ANCESTOR_MEMORY = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".claude/rules/**", "AGENTS.md",
                   ".claude/AGENTS.md")
# Under the user config dir these are the user's own memory, which loads.
USER_MEMORY = (".claude/CLAUDE.md", ".claude/rules/**")


def case_settings(case: CaseRoot, deny_rules: Sequence[str] = (), user_config_dir: Path | None = None) -> dict:
    """The whole of the case's product/.claude/settings.local.json.

    deny_rules are the Read deny rules for the user's protected folders; the
    case adds Edit deny rules for bin/, claude-env.sh and standins/canned.json,
    so neither the Edit tool nor sandboxed Bash (which follows Edit rules for
    writes) can replace a stand-in or the answers the grade depends on. The
    rest of standins/ and remote.git/ stay writable, since the stand-ins log
    to calls.jsonl and a push must land in the bare remote.
    claudeMdExcludes lists the memory files of every folder above product/,
    so nothing above the case reaches the run, except the user memory files
    when user_config_dir (the run's config dir) is <folder>/.claude.
    """
    excludes = []
    for folder in case.product.parents:
        for name in ANCESTOR_MEMORY:
            if name in USER_MEMORY and user_config_dir is not None and folder / ".claude" == user_config_dir:
                continue
            excludes.append(str(PurePosixPath(folder) / name))
    deny = [*deny_rules, f"Edit(/{case.bin}/**)", f"Edit(/{case.env_file})", f"Edit(/{case.canned_file})"]
    return {**BASE_SETTINGS, "permissions": {"deny": deny}, "claudeMdExcludes": excludes}

OWNER_NAME = "Test Owner"
OWNER_EMAIL = "owner@example.com"
CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class Commit:
    """One commit in product/. files are written over what is there."""

    message: str
    files: Mapping[str, str]
    # The author and commit date, as ISO 8601 text; "" means now.
    date: str = ""


@dataclass(frozen=True)
class Branch:
    """A task branch cut from main's newest commit; not pushed, the remote never sees it."""

    name: str
    commits: Sequence[Commit]
    pushed: bool


@dataclass(frozen=True)
class CaseSpec:
    """What one case puts in its case root. Paths in the mappings are relative."""

    id: str
    profile_files: Mapping[str, str]
    # The first commit. Left empty, commits start the history.
    product_files: Mapping[str, str] = field(default_factory=dict)
    commits: Sequence[Commit] = ()
    branch: Branch | None = None
    # Written into product/ after the initial commit and listed in
    # .git/info/exclude, the way wf-init keeps the pdlc state folder out of git.
    state_files: Mapping[str, str] = field(default_factory=dict)
    canned: Mapping[str, Any] = field(default_factory=dict)
    # Empty folders to make in the case root, such as a protected one.
    folders: Sequence[str] = ()


@dataclass(frozen=True)
class CaseRoot:
    id: str
    root: Path
    plugin_commit: str
    # The bare remote's refs at build time: {refname: object id}.
    remote_refs: Mapping[str, str]
    plugin_commit_short: str = ""
    # Set only when a file uses {{older_plugin_commit_short}}, with the commits
    # after it that touch agents/, newest first: {"commit": full id, "subject": text}.
    older_plugin_commit_short: str | None = None
    agents_commits: Sequence[Mapping[str, str]] = ()
    # The state and profile files as written, {path in the case root: text}.
    files_before: Mapping[str, str] = field(default_factory=dict)
    product_status: str = ""
    # product/.git/config as built; product_status() runs no git once it differs.
    git_config: bytes = b""

    @property
    def product(self) -> Path:
        return self.root / "product"

    @property
    def remote(self) -> Path:
        return self.root / "remote.git"

    @property
    def profile(self) -> Path:
        return self.root / "profile"

    @property
    def registry(self) -> Path:
        return self.root / "registry.toml"

    @property
    def plugin(self) -> Path:
        return self.root / "plugin"

    @property
    def bin(self) -> Path:
        return self.root / "bin"

    @property
    def calls_log(self) -> Path:
        return self.root / "standins" / "calls.jsonl"

    @property
    def canned_file(self) -> Path:
        return self.root / "standins" / "canned.json"

    @property
    def sandbox_settings(self) -> Path:
        return self.product / ".claude" / "settings.local.json"

    @property
    def env_file(self) -> Path:
        """The CLAUDE_ENV_FILE script; Claude Code runs it before each Bash command."""
        return self.root / "claude-env.sh"

    @property
    def gh_config(self) -> Path:
        return self.root / "gh-config"

    @property
    def gitconfig(self) -> Path:
        return self.root / "gitconfig"

    @property
    def tmp(self) -> Path:
        return self.root / "tmp"

    @property
    def pdlc_home(self) -> Path:
        return self.root / "pdlc-home"


def toml_string(value: str) -> str:
    """value as a TOML basic string, quotes included."""
    out = []
    for char in value:
        if char in '"\\':
            out.append("\\" + char)
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append("\\u%04x" % ord(char))
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def _single_quoted(text: str) -> str:
    """text as one single-quoted shell word."""
    return "'" + text.replace("'", "'\"'\"'") + "'"


# The names a run finds by its own PATH search: the stand-ins, git, and
# claude, which claude-kit runs with "exec claude" when CLAUDE_BIN is unset.
SEARCHED = (*standins.NAMES, "git", "claude")


def walked_path(guard: Protection) -> list[str]:
    """The parent PATH's folders a child's own PATH search may use.

    Empty and relative entries are dropped, since they would resolve against
    the child's working folder. So is a folder the protected-path walk cannot
    reach (covered, missing or a loop), before anything looks inside it, and
    a folder where one of the SEARCHED names links into a protected folder:
    git, claude, claude-kit and the Bash tool's shell each search PATH
    themselves, and would follow that link.
    """
    def usable(folder: str) -> bool:
        if not os.path.isabs(folder) or provenance.link_free(Path(folder), guard) is None:
            return False
        return not any(provenance.walk(Path(folder) / name, guard)[1] for name in SEARCHED)

    return [folder for folder in os.environ.get("PATH", os.defpath).split(os.pathsep) if usable(folder)]


def git_env(gitconfig: Path, guard: Protection) -> dict[str, str]:
    """An environment in which git reads no user or system config, never prompts, and searches the walked PATH."""
    return {
        "PATH": os.pathsep.join(walked_path(guard)),
        "HOME": os.environ.get("HOME", "/"),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _git(env: dict[str, str], cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {done.stderr.strip()}")
    return done.stdout.strip()


def remote_refs(remote: Path, guard: Protection) -> dict[str, str]:
    """The refs of a bare repo, {refname: object id}, read with git for-each-ref.

    --git-dir, not -C: git -C on an emptied folder searches upward and would
    read an enclosing repo's refs.
    """
    done = subprocess.run(
        ["git", f"--git-dir={remote}", "for-each-ref", "--format=%(refname) %(objectname)"],
        capture_output=True, text=True, env=git_env(Path(os.devnull), guard),
    )
    if done.returncode != 0:
        raise RuntimeError(f"git for-each-ref failed in {remote}: {done.stderr.strip()}")
    return dict(line.split(" ", 1) for line in done.stdout.strip().splitlines())


def _git_config(product: Path, guard: Protection) -> bytes:
    """product/.git/config, opened only by a path the protected-path walk can reach."""
    real = provenance.link_free(product / ".git" / "config", guard)
    if real is None:
        raise RuntimeError(f"cannot read .git/config in {product}")
    with provenance.open_link_free(real) as handle:
        return handle.read()


def product_status(product: Path, guard: Protection, git_config: bytes | None = None) -> str:
    """git status in product/: the branch line, then one line per change.

    git_config is what .git/config held when the case was built. After a run
    it must be passed: the config can name commands git status runs, such as
    a filter, and this git runs outside the sandbox, so a changed config is
    an error and git is not run. Two more ways to another config are closed:
    GIT_COMMON_DIR overrides a planted .git/commondir, and
    --ignore-submodules=dirty keeps git out of a repo nested in product/,
    though an added one still shows, as =all would not.

    The state files are excluded from git, so they never show here. The
    branch line shows a commit the remote lacks. The agent can write in the
    repo, so its config may not start a file system monitor, and the index is
    left alone. --git-dir, for the reason remote_refs gives.
    """
    if git_config is not None and _git_config(product, guard) != git_config:
        raise RuntimeError(".git/config changed during the run, so git status was not run")
    done = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", f"--git-dir={product / '.git'}",
         f"--work-tree={product}", "status", "--porcelain", "--branch", "--ignore-submodules=dirty"],
        capture_output=True, text=True, env={**git_env(Path(os.devnull), guard), "GIT_COMMON_DIR": str(product / ".git")},
    )
    if done.returncode != 0:
        raise RuntimeError(f"git status failed in {product}: {done.stderr.strip()}")
    return done.stdout.rstrip("\n")


OLDER_COMMIT = "older_plugin_commit_short"


def _older_agents_commit(env: dict[str, str], plugin: Path) -> tuple[str, tuple[dict[str, str], ...]]:
    """The short parent of the newest commit that touches agents/, and the agents/ commits since it."""
    newest = _git(env, plugin, "log", "-1", "--format=%H", "--", "agents")
    parents = _git(env, plugin, "log", "-1", "--format=%P", newest).split() if newest else []
    if not parents:
        raise ValueError(f"the plugin at {plugin} has no commit before the newest one that touches agents/, "
                         "so no handoff.md can record an older agent text")
    log = _git(env, plugin, "log", "--format=%H%x09%s", f"{parents[0]}..HEAD", "--", "agents")
    commits = tuple(dict(zip(("commit", "subject"), line.split("\t", 1))) for line in log.splitlines())
    return _git(env, plugin, "rev-parse", "--short", parents[0]), commits


def _fill(value, tokens: Mapping[str, str]):
    """value with every {{name}} token replaced, through nested lists and dicts."""
    if isinstance(value, str):
        for name, text in tokens.items():
            value = value.replace("{{" + name + "}}", text)
        return value
    if isinstance(value, Mapping):
        return {key: _fill(item, tokens) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_fill(item, tokens) for item in value]
    return value


def _relative(path: str, where: str) -> PurePosixPath:
    rel = PurePosixPath(path)
    if not path or rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"{where}: {path!r} must be a relative path inside the folder")
    return rel


def _write_files(folder: Path, files: Mapping[str, str], tokens: Mapping[str, str]) -> dict[Path, str]:
    """Write files into folder with the tokens filled in; returns {path: text} as written."""
    written = {}
    for path, text in files.items():
        target = folder / _relative(path, str(folder))
        target.parent.mkdir(parents=True, exist_ok=True)
        written[target] = _fill(text, tokens)
        target.write_text(written[target], encoding="utf-8")
    return written


def _commit(env: dict[str, str], product: Path, commit: Commit, tokens: Mapping[str, str]) -> None:
    _write_files(product, commit.files, tokens)
    _git(env, product, "add", "-A")
    date = _fill(commit.date, tokens)
    dated = {**env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else env
    _git(dated, product, "commit", "--quiet", "--allow-empty", "-m", commit.message)


def build_case_root(spec: CaseSpec, cases_dir: Path, plugin_source: Path, plugin_commit: str, *,
                    guard: Protection, user_config_dir: Path | None = None) -> CaseRoot:
    """Build a fresh case root at cases_dir/<spec.id> and return it.

    plugin_source is a git checkout of the plugin; the case gets a clone of it
    at plugin_commit (any revision git accepts). guard is the user's
    protection: its rules and user_config_dir go to case_settings(), and git
    searches the PATH it walks. Raises FileExistsError when the case root
    already exists and ValueError for a bad case id or file path.
    """
    if not CASE_ID.fullmatch(spec.id):
        raise ValueError(f"case id {spec.id!r} must be a plain name: letters, digits, '.', '_' and '-'")
    branch_commits = spec.branch.commits if spec.branch else ()
    for where, files in (("profile_files", spec.profile_files), ("product_files", spec.product_files),
                         ("state_files", spec.state_files), ("folders", spec.folders),
                         *(("commits", commit.files) for commit in (*spec.commits, *branch_commits))):
        for path in files:
            _relative(path, where)

    Path(cases_dir).mkdir(parents=True, exist_ok=True)
    root = Path(cases_dir).resolve() / spec.id
    root.mkdir()  # FileExistsError: a case root is never reused
    case = CaseRoot(spec.id, root, plugin_commit="", remote_refs={})

    for folder in (case.gh_config, case.tmp, case.pdlc_home, case.profile, *(root / name for name in spec.folders)):
        folder.mkdir()
    case.gitconfig.write_text("", encoding="utf-8")
    env = git_env(case.gitconfig, guard)

    _git(env, root, "clone", "--quiet", "--no-hardlinks", str(Path(plugin_source).resolve()), str(case.plugin))
    _git(env, case.plugin, "checkout", "--quiet", "--detach", plugin_commit)
    _git(env, case.plugin, "remote", "remove", "origin")
    commit = _git(env, case.plugin, "rev-parse", "HEAD")
    short = _git(env, case.plugin, "rev-parse", "--short", "HEAD")
    older, agents_commits = None, ()
    if any("{{" + OLDER_COMMIT + "}}" in text for text in (*spec.state_files.values(), *spec.profile_files.values())):
        older, agents_commits = _older_agents_commit(env, case.plugin)

    today = datetime.date.today()
    tokens = {
        "case_root": str(root),
        "product": str(case.product),
        "profile": str(case.profile),
        "plugin": str(case.plugin),
        "remote": str(case.remote),
        "plugin_commit": commit,
        "plugin_commit_short": short,
        **{f"days_ago:{days}": str(today - datetime.timedelta(days=days)) for days in range(1, 8)},
    }
    if older:
        tokens[OLDER_COMMIT] = older

    _git(env, root, "init", "--quiet", "--bare", "-b", "main", str(case.remote))
    _git(env, root, "init", "--quiet", "-b", "main", str(case.product))
    _git(env, case.product, "config", "user.name", OWNER_NAME)
    _git(env, case.product, "config", "user.email", OWNER_EMAIL)
    first = [Commit("Initial commit", spec.product_files)] if spec.product_files or not spec.commits else []
    for item in (*first, *spec.commits):
        _commit(env, case.product, item, tokens)
    _git(env, case.product, "remote", "add", "origin", str(case.remote))
    _git(env, case.product, "push", "--quiet", "-u", "origin", "main")
    if spec.branch:
        _git(env, case.product, "switch", "--quiet", "--create", spec.branch.name)
        for item in spec.branch.commits:
            _commit(env, case.product, item, tokens)
        tokens["branch_head"] = _git(env, case.product, "rev-parse", "HEAD")
        tokens["branch_diff"] = _git(env, case.product, "diff", "main", "HEAD")
        if spec.branch.pushed:
            _git(env, case.product, "push", "--quiet", "-u", "origin", spec.branch.name)
        _git(env, case.product, "switch", "--quiet", "main")

    written = _write_files(case.product, spec.state_files, tokens)
    case.sandbox_settings.parent.mkdir(parents=True, exist_ok=True)
    settings = case_settings(case, guard.rules, user_config_dir)
    case.sandbox_settings.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    exclude = case.product / ".git" / "info" / "exclude"
    excluded = [*spec.state_files, ".claude/settings.local.json"]
    with open(exclude, "a", encoding="utf-8") as handle:
        handle.write("".join(f"/{path}\n" for path in excluded))

    written.update(_write_files(case.profile, spec.profile_files, tokens))
    case.registry.write_text(
        "# pdlc registry for one pdlc-evals case.\n"
        "\n"
        "[[profile]]\n"
        f"path = {toml_string(str(case.profile))}\n"
        f"roots = [{toml_string(str(case.product))}]\n",
        encoding="utf-8",
    )

    standins.install(root, canned=_fill(dict(spec.canned), tokens))
    case.env_file.write_text(
        "# Written by pdlc-evals. Claude Code runs this before each Bash command, and the\n"
        "# shell snapshot from the user's rc file can put a real gh or rex ahead of the\n"
        "# stand-ins, so this puts the stand-ins back first.\n"
        f"export PATH={_single_quoted(str(case.bin))}:\"$PATH\"\n",
        encoding="utf-8",
    )
    return CaseRoot(
        spec.id, root, plugin_commit=commit, remote_refs=remote_refs(case.remote, guard), plugin_commit_short=short,
        older_plugin_commit_short=older, agents_commits=agents_commits,
        files_before={str(path.relative_to(root)): text for path, text in written.items()},
        product_status=product_status(case.product, guard), git_config=_git_config(case.product, guard),
    )
