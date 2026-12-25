"""Shared fixtures. Every test is offline and never starts a real claude."""

import builtins
import contextlib
import io
import os
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

# Under this flag the launcher refuses claude and claude-kit outright, and any
# config that is not offline, so no test can start a paid run, whatever
# PDLC_EVALS_LIVE says.
os.environ["PDLC_EVALS_REFUSE_REAL_CLAUDE"] = "1"


@pytest.fixture(autouse=True)
def hermetic_shell(tmp_path_factory, monkeypatch):
    """An empty HOME, bash as SHELL, no pdlc registry and no managed settings.

    So the launcher's shell check never sources the user's rc files, and no
    test reads the user's real pdlc registry or profiles.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", shutil.which("bash"))
    monkeypatch.setenv("PDLC_REGISTRY", str(home / "no-registry.toml"))
    # No managed settings or CLAUDE.md from this machine reach a test.
    monkeypatch.setattr("pdlc_evals.provenance.SYSTEM_DIR", home / "no-managed-settings")
    monkeypatch.setattr("pdlc_evals.provenance.MANAGED_PREFERENCES", home / "no-managed-preferences")
    return home


# os calls that do not follow a path's last part, so a link there is not entered.
NO_FOLLOW = {"lstat", "readlink"}


@contextlib.contextmanager
def touched():
    """Record (call, path) for every lookup, listing and open made inside the block."""
    seen = []
    patched = [(os, name) for name in ("scandir", "stat", "lstat", "readlink", "open")] + [(builtins, "open"), (io, "open")]
    saved = [(module, name, getattr(module, name)) for module, name in patched]
    for module, name, real in saved:

        def spy(path, *args, real=real, name=name, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)):
                seen.append((name, os.fsdecode(path)))
            return real(path, *args, **kwargs)

        setattr(module, name, spy)
    try:
        yield seen
    finally:
        for module, name, real in saved:
            setattr(module, name, real)


def reached(seen, folder):
    """The recorded calls that looked up, listed or opened folder or anything under it.

    Each path is resolved here, after the fact, so a call that went through
    a link into folder counts. Only the test's own temp tree is resolved.
    """
    top = os.path.realpath(folder).lower()
    hits = []
    for name, path in seen:
        if name in NO_FOLLOW:
            real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
        else:
            real = os.path.realpath(path)
        if real.lower() == top or real.lower().startswith(top + "/"):
            hits.append((name, path))
    return hits


def within(seconds, work, release=None):
    """work()'s result, or a test failure if it has not returned after seconds.

    release() runs first on a hang, to free what work is stuck on.
    """
    outcome = []
    runner = threading.Thread(target=lambda: outcome.append(work()), daemon=True)
    runner.start()
    runner.join(seconds)
    if runner.is_alive():
        if release:
            release()
        raise AssertionError(f"still running after {seconds} seconds")
    assert outcome, "work raised; see the thread's traceback above"
    return outcome[0]


def git(cwd, *args):
    """Run git with no user or system config, so the machine's settings never leak in."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=True)
    return done.stdout.strip()


@pytest.fixture(scope="session")
def plugin_source(tmp_path_factory):
    """A tiny plugin repo named pdlc with two commits: returns (path, [first, second])."""
    path = tmp_path_factory.mktemp("plugin-source")
    git(path, "init", "--quiet", "-b", "main")
    commits = []
    for number in (1, 2):
        (path / ".claude-plugin").mkdir(exist_ok=True)
        (path / ".claude-plugin" / "plugin.json").write_text('{"name": "pdlc"}\n')
        (path / "agents").mkdir(exist_ok=True)
        (path / "agents" / "coordinator.md").write_text(f"Coordinator agent text, version {number}.\n")
        git(path, "add", "-A")
        git(path, "-c", "user.name=Test Owner", "-c", "user.email=owner@example.com", "commit", "--quiet", "-m", f"v{number}")
        commits.append(git(path, "rev-parse", "HEAD"))
    return path, commits


@pytest.fixture(scope="session")
def plugin_history(tmp_path_factory):
    """A plugin repo named pdlc: two commits touch agents/ (agents_1, agents_2), then one that does not (head)."""
    path = tmp_path_factory.mktemp("plugin-history")
    git(path, "init", "--quiet", "-b", "main")

    def commit(message, files):
        for name, text in files.items():
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            (path / name).write_text(text)
        git(path, "add", "-A")
        git(path, "-c", "user.name=Test Owner", "-c", "user.email=owner@example.com", "commit", "--quiet", "-m", message)
        return git(path, "rev-parse", "HEAD")

    first = commit("Agent text, version 1", {".claude-plugin/plugin.json": '{"name": "pdlc"}\n',
                                             "agents/coordinator.md": "Coordinator agent text, version 1.\n"})
    second = commit("Agent text, version 2", {"agents/coordinator.md": "Coordinator agent text, version 2.\n"})
    head = commit("Describe the plugin", {"README.md": "A plugin.\n"})
    return SimpleNamespace(path=path, agents_1=first, agents_2=second, head=head)
