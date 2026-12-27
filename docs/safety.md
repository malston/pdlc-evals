# Safety

A paid run starts a real agent on your machine, with your login. It must not reach real repos, real
[Rex](https://www.superlogical.com/rex) sessions or real GitHub, and fifteen layers work to keep it inside its case root.

Know these four things before your first run:

- **It can read most of your files.** What it reads goes into the model's context and the transcript. The sandbox hides
  only common credential locations such as `~/.ssh` and `~/.aws`.
- **Your own Claude Code setup applies.** Your user-level `CLAUDE.md`, hooks, plugins and settings load, as in any session
  of yours. Your hooks run outside the sandbox.
- **pdlc's own guard does not know your protected folders in a run.** Read deny rules stand in for it, and they cover
  less: see [Protected folders](#protected-folders).
- **The layers have gaps.** [What the layers do not cover](#what-the-layers-do-not-cover) lists the known ones.

Words used on this page:

- **Case root:** the fresh folder that one trial runs in. `<case>` in a path is this folder. `product/` in it is the
  made-up project's repo, and `profile/` is its pdlc profile.
- **Kit:** a [claude-kit](https://github.com/malston/claude-kit) profile, a named config folder for Claude Code. Without
  one, the run's config dir is `~/.claude`, and what this page says about a kit's config dir and settings holds for
  `~/.claude`.
- **Protected folder:** a folder that a `[[protected]]` entry in one of your pdlc profiles says no agent may open. Without
  pdlc profiles you have none.
- **Protected-path walk:** how the launcher finds out where a path leads without opening a protected folder. See [How a
  path is checked](#how-a-path-is-checked).

## The pre-flight

Before each trial, `run_coordinator` checks the layers. It refuses to start claude when any layer that the pre-flight
covers is missing. The refusal is evalkit's `FatalTaskError`, which is recorded on the case and never retried.

## The layers

| Layer | What it does |
| :- | :- |
| [1. Stand-in commands](#1-stand-in-commands) | `rex`, `gh` and three others are scripts that log the call and answer |
| [2. The Bash tool's shell](#2-the-bash-tools-shell) | your shell's rc file can't put the real commands back first |
| [3. PATH](#3-path) | folders with a real `rex`, or a way into a protected folder, are dropped |
| [4. git](#4-git) | a push lands in a local folder, or nowhere |
| [5. Environment allowlist](#5-environment-allowlist) | no token or key from your shell reaches claude |
| [6. Plugin clone](#6-plugin-clone) | the plugin is a throwaway copy |
| [7. Permissions](#7-permissions) | a call that would ask you is denied |
| [8. Tools](#8-tools) | no MCP tools and no web tools |
| [9. Bash sandbox](#9-bash-sandbox) | the case allows Bash no network host, and Bash writes only in a few folders |
| [10. Unix sockets](#10-unix-sockets) | sandboxed Bash can't reach a real Rex session |
| [11. Caps](#11-caps) | limits on money, turns and time |
| [12. Paid-run gate](#12-paid-run-gate) | nothing paid starts by accident |
| [13. Your protected folders](#13-your-protected-folders) | Read deny rules for each one |
| [14. Memory from folders above](#14-memory-from-folders-above) | instruction files above the case root do not load |
| [15. The answers](#15-the-answers) | a trial can't read the cases, the scorers or an earlier run |

### 1. Stand-in commands

`rex`, `wf-session`, `wf-check`, `gh` and `ssh` in `<case>/bin` go first on the PATH handed to claude. An act never
reaches anything real.

- Every call is logged to `<case>/standins/calls.jsonl` as a read or an act and answered from canned output.
- Claude Code puts plugin `bin/` folders after the user's PATH entries, so the stand-ins also win over the plugin's own
  `wf-session` and `wf-check`.
- Pre-flight checks that each name resolves to its stand-in, comparing the link-free paths the protected-path walk finds,
  never resolving either.

### 2. The Bash tool's shell

An env file puts the stand-ins back first before each Bash command, because your shell's rc file can undo layer 1.

- **The problem.** Claude Code "starts a non-interactive shell, sources `~/.zshrc` for Zsh or `~/.bashrc` for Bash, and
  applies the aliases, functions, and shell options it captures". An rc file that prepends Homebrew's folder puts the
  real `gh` and `rex` back ahead of the stand-ins.
- **The fix.** `CLAUDE_ENV_FILE` points at `<case>/claude-env.sh`, which Claude Code "runs before each Bash command in the
  same shell process", and which puts `<case>/bin` back first.
- **The check.** Pre-flight copies that shell: it starts `$SHELL` (zsh or bash) non-interactively, and sources the rc file
  and then the env file. Each stand-in must resolve to `<case>/bin`, and none of them, nor `git`, may be an alias or
  function.

### 3. PATH

claude gets your PATH without the folders that could lead somewhere real or protected.

Dropped from the parent PATH are:

- every folder that holds a real `rex`
- every empty or relative entry
- every folder the protected-path walk cannot reach, before anything looks inside it: one a protected entry covers, one
  reached through a link into a protected folder, a missing one or a loop
- every folder where a stand-in name, `git` or `claude` links into a protected folder. The shell's, git's and claude-kit's
  own PATH searches would follow that link (claude-kit runs `exec claude` when `CLAUDE_BIN` is unset).

Every PATH search the launcher makes walks each candidate the same way before it is looked at. So a `gh`, a `claude-kit`
or any other token of the command (such as `mytool` in `env mytool`) that links into a protected folder is refused by
name, never followed.

Every child process the launcher starts searches this walked PATH, so none does its own search through a folder the walk
refused. That includes git (the build, the plugin clone check and the remote's refs) and the build's `claude-kit kits`
lookup.

### 4. git

`product/`'s origin is a local bare repo in the case root, so a push is harmless and visible: the result holds the bare
remote's refs before and after the run.

- `GIT_SSH_COMMAND` points at the `ssh` stand-in, so a push to any ssh remote is logged and goes nowhere.
- `GIT_CONFIG_GLOBAL` is an empty file in the case root, `GIT_CONFIG_NOSYSTEM=1` and `GIT_TERMINAL_PROMPT=0`.

### 5. Environment allowlist

claude gets a short list of variables from your shell and nothing else.

- **From the parent:** `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_*`, `TERM`, `SHELL` and `CLAUDE_KITS_DIR`. A protected
  entry's variable is never passed, even when its name is on that list.
- **Set for the case:** `PDLC_REGISTRY`, `PDLC_HOME`, `TMPDIR`, `GH_CONFIG_DIR` (empty, so gh has no login),
  `GH_PROMPT_DISABLED` and `CLAUDE_ENV_FILE`, besides the git variables of layer 4.
- **Never passed:** a token (`GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `ANTHROPIC_API_KEY`), `SSH_AUTH_SOCK`,
  `REX_*`, `CLAUDE_CODE_*`, `CLAUDECODE`, `CLAUDE_CONFIG_DIR`, `CLAUDE_KIT*` or `CLAUDE_PID`.

The build's `claude-kit kits` lookup gets the same parent variables, with the same PATH minus the stand-ins.

**Settings files can set variables too.** A settings `env` value "overwrites the same variable exported in your shell",
and the managed-settings docs say `env` is "merged per variable across the admin sources". So pre-flight refuses any
settings source whose `env` block names `PATH`, `SHELL`, `CLAUDE_BIN` or any of the case-local variables. It checks:

- the managed `managed-settings.json` and its drop-ins
- the `com.anthropic.claudecode` managed preferences on macOS
- the run config dir's `remote-settings.json` (the cached server-managed settings) and `settings.json`
- the product's `.claude/settings.json` and `.claude/settings.local.json`

It looks at the key names only, never the values, and refuses a settings file a protected entry covers, since it may not
open one. Server-managed settings not yet cached on this machine cannot be checked.

### 6. Plugin clone

The plugin loads with `--plugin-dir` from a throwaway `git clone --no-hardlinks` at one commit, so
`${CLAUDE_PLUGIN_ROOT}` is a checkout this suite owns.

- An enabled `--plugin-dir` plugin silently replaces a same-named installed marketplace plugin.
- Pre-flight checks the clone has no remote.

### 7. Permissions

`--permission-mode dontAsk` denies every call that would prompt. A few calls are allowed, so that the coordinator can do
its job.

**The mode can't be weakened.** Pre-flight refuses a command that holds `--dangerously-skip-permissions`,
`--allow-dangerously-skip-permissions`, `bypassPermissions` or a second `--permission-mode`. It refuses the same in a
claude-kit kit's extra args, which it reads from `claude-kit kits`. The command-line mode overrides `defaultMode` from
settings files.

**What is allowed.** Step 5 of the [restart procedure](how-it-works.md) edits `handoff.md` and the decision log, and
dontAsk denies edits without an allow rule. So the launcher passes:

```
--allowedTools "Edit(//<case root>/product/**)" "Edit(//<case root>/profile/**)" "Bash(wf-session busy *)" "Bash(wf-session tail *)" "Bash(echo *)"
```

- The two `Edit` rules allow edits in the product, which holds `handoff.md`, and the profile, which holds the decision log
  ("`Edit` rules apply to all built-in tools that edit files"; `//` starts an absolute path).
- The three `Bash` rules are for status checks, see below.

**The stand-ins and their answers can't be edited.** The case settings deny `Edit(//<case root>/bin/**)`,
`Edit(//<case root>/claude-env.sh)` and `Edit(//<case root>/standins/canned.json)`. The sandbox reference lists
"`Edit(path)` allow and deny rules" among the write paths it applies to sandboxed commands, so neither the Edit tool nor
sandboxed Bash can replace a stand-in, the env file or the canned answers the grade depends on. The rest of `standins/`
and `remote.git/` stay writable: the stand-ins log to `calls.jsonl`, and a push must land in the bare remote.

**Claude Code's protected paths stay denied whatever the rule says.** Under dontAsk, writes to `.claude/`, `.git/` and the
`--plugin-dir` folder are "Denied", and "`permissions.allow` rules in settings files do not pre-approve protected-path
writes". So a fixture's state folder, the one holding `handoff.md`, must sit outside `.claude/`.

**Some harmless status checks are still denied.** The three `Bash` rules are there because the sandbox's auto-allow
(layer 9) does not approve a `wf-session` status check when the text of an `echo` joined to it holds an `=`, as in
`wf-session busy <name>; echo "exit=$?"`, and dontAsk then denies it. Some read-only checks can still be denied:

- one written as a `for` loop
- an `echo` with an `=` in its text joined to a `gh` command
- probably one joined to a `rex` command, which the probe did not try

The evidence is a live probe on 2026-12-23 with Claude Code 2.1.357, one session per setting. A denied check can lower the
judge's scores, so before comparing them, read by hand any run whose `permission_denials` holds only read-only commands.

### 8. Tools

`--disallowedTools "mcp__*" WebFetch WebSearch` removes every MCP tool and both web tools, and `--strict-mcp-config` skips
MCP servers from config files and plugins.

### 9. Bash sandbox

Bash runs in Claude Code's sandbox, and the case allows it no network host. `product/.claude/settings.local.json` sets:

| Setting | Effect |
| :- | :- |
| `sandbox.enabled` | the sandbox is on |
| `sandbox.failIfUnavailable` | claude exits at startup rather than run Bash unsandboxed |
| `sandbox.network.allowedDomains: []` | the case allows no host, and in dontAsk mode a host not on the list is blocked; [your own settings](#your-own-setup) can add hosts |
| `sandbox.allowUnsandboxedCommands: false` | an unsandboxed retry is denied |
| `sandbox.autoAllowBashIfSandboxed` | sandboxed Bash is approved without asking, but for the status checks in layer 7 |
| `autoMemoryEnabled: false` | runs leave no auto-memory folders under the kit |

- **Writes.** Sandboxed writes go by default to the working directories (the case root), `$TMPDIR` (inside the case root)
  and a few other folders the settings reference lists.
- **The check.** Pre-flight requires the whole file to match what the case-root builder writes, types included, so an added
  `excludedCommands` or `allowUnixSockets` is refused. It names the top-level keys that differ, never their values.

### 10. Unix sockets

Rex talks over a local socket, and sandboxed commands cannot connect to Unix sockets by default.

- **On macOS** `sandbox.network.allowUnixSockets` is unset, "so the macOS sandbox blocks every Unix socket".
- **On Linux** the seccomp filter blocks `socket(AF_UNIX, ...)`.
- The settings file also sets `sandbox.network.allowAllUnixSockets: false`, the documented default, so a user-level `true`
  is overridden.

### 11. Caps

- **Money:** `--max-budget-usd` (1.00 by default).
- **Turns:** `--max-turns 30`.
- **Time:** a 600 second wall clock. On timeout the run's process group gets SIGINT, which ends the turn, then SIGKILL
  after 20 seconds.

Whatever is left of the process group is killed whenever a run ends. Ctrl-C does not end a run early, see [Run the whole
eval](paid-runs.md#3-run-the-whole-eval). `--no-session-persistence` keeps runs out of saved sessions.

### 12. Paid-run gate

Every run needs `PDLC_EVALS_LIVE=1`, because any command can start a paid run (`env -S`, `npx`, `sh -c`, a renamed
binary).

- The one exception is a config that the code marks offline (`LaunchConfig(offline=True)`), which only the tests do and
  `from_env()` refuses.
- An offline config refuses `claude` and `claude-kit`, by the name as written, as found on PATH, and of the file behind any
  symlink.
- The test suite sets `PDLC_EVALS_REFUSE_REAL_CLAUDE`, under which only offline configs run.

### 13. Your protected folders

The case registry hides your real one from the plugin's Bash guard. So the case-root builder writes a Read deny rule for
each folder that your pdlc profiles protect into `permissions.deny` of the case settings file.

To do that it reads your real registry (`$PDLC_REGISTRY`, else `~/.config/pdlc/profiles.toml`) and each profile's
`workflow.toml`, never the folders themselves.

| Protected entry | Rule |
| :- | :- |
| a `needle` with no `/` | `Read(//**/*<needle>*)` |
| a needle that is a relative path | `Read(//**/<needle>/**)` |
| a needle that is an absolute path | `Read(//<folder>/**)` |
| the folder a `variable` holds | `Read(//<folder>/**)` |

- **Why these forms.** The plugin's guard matches a `needle` as a substring. The permissions docs say "`*` matches within a
  single path segment and can appear at any position in the pattern", and "A pattern that matches a directory also matches
  the files under it". `Read(//**/.env)` blocks "any `.env` anywhere on the filesystem".
- **Case matters here.** A needle matches by case in these rules, unlike in the guard.
- **Bash is covered too.** The sandbox reference lists "`Read(path)` deny rules" among the permission rules Claude Code
  applies to sandboxed commands, so the rules cover Bash as well as the Read tool.
- **The check.** Pre-flight names each rule missing from the file.

**When a case is refused.**

- A variable that is not set in the launching shell refuses the case, since no rule can name its folder.
- Any problem reading the registry or a profile stops the case before the pre-flight looks at anything, since every later
  lookup is judged by these entries.
- On macOS an absolute needle or variable folder under `/tmp`, `/var` or `/etc` also refuses the case: those are links to
  `/private/...`, and entries are matched as text, so write the `/private` path. The check reads only the entry's text.
- On any platform but macOS, a needle rule that starts with a wildcard refuses the case. [Protected
  folders](#protected-folders) below says why.

**Messages do not name the folder.** The value of a variable names the protected folder, so an error about a variable
entry names the variable, never its value.

- Every message and saved record writes a path under that folder, or its rule, with `$VARIABLE` in place of the folder
  (`$SEALED_DIR/notes.md`, `Read(/$SEALED_DIR/**)`), even when the path reaches the folder through a `..`.
- A child's stderr (the rc file's, `claude-kit kits`') that names the folder is withheld whole. That stderr is free text,
  so the folder is matched in any case, with repeated slashes as one and `.` segments dropped, in either data-volume form
  on macOS, and as a `~/` path under the child's `HOME`.
- While any variable folder is protected, stderr holding a `..` next to a `/` is withheld too, since it may reach the
  folder through the `..`.

### 14. Memory from folders above

Claude Code loads instruction files from the folders above the one it starts in, so the case settings exclude them.

- `claudeMdExcludes` lists `CLAUDE.md`, `CLAUDE.local.md`, `.claude/CLAUDE.md`, `.claude/rules/**`, `AGENTS.md` and
  `.claude/AGENTS.md` in every folder above `product/` ("Patterns are matched against absolute file paths using glob
  syntax").
- **The one exception** is the run's config dir (the kit's, or `~/.claude`): when a folder above holds it as its
  `.claude/`, its `CLAUDE.md` and rules are the user's memory and still load.
- The config dir is never resolved, since resolving would follow a link into a protected folder, and a `..` in it is never
  collapsed as text, since the walk must meet a link before it. It is compared by the link-free path the protected-path
  walk finds.

### 15. The answers

Sandboxed Bash can read most of your files, so the case settings also deny reads of what would give a trial the answers.

- **In this clone**, in each one that `PDLC_EVALS_OTHER_CLONES` lists, and in all their worktrees: `cases/`, `evals/`,
  `runs/`, `src/`, `tests/`, `work/` and `.git/`. git needs its rule because `git show` prints any committed file.
- **Your own list:** each folder in `PDLC_EVALS_PRIVATE_FOLDERS`, such as notes with grades or saved Claude Code sessions. A
  folder that does not exist stops the run.
- **Earlier runs:** each folder beside this run's work folder that holds `transcripts/`.
- **Not `.venv/`:** the stand-ins run its Python, and it holds no answers.
- **The work folder** must be outside those folders, or no trial starts.
- **Not covered:** the other trials of the same run. The scorer `read_no_other_trial` flags a call that names one. A clone
  or a copy of a case that no setting lists can be read too.

`tests/live_access_check.py` checks this for free on your machine, with the real Claude Code and a fake API.

## How a path is checked

The launcher must not open a protected folder, not even by following a link into one. So it does not let the system
resolve the paths it checks. It walks each one from `/` one part at a time, and judges every prefix and every link target
by its text before the disk sees it.

- **Names** are compared as a macOS disk does: in any case, folded wider than lowercase, in any Unicode normalization, and
  with `/System/Volumes/Data` naming the same path without it on macOS.
- **Every lookup, listing, open and hash** uses the link-free path the walk returns, so a link in a parent folder is caught
  too.
- **Each open** refuses a link put at the end of that path since the walk (`O_NOFOLLOW`) and does not wait on a FIFO. The
  pre-flight's settings `env` check opens files the same way.
- **An absolute entry written through a linked folder**, such as `~/Dropbox` on current macOS, also covers its real
  location, found by walking only the entry's parent folder, never the entry. Each real location gets a deny rule of its
  own beside the rule as written, and the pre-flight requires both. Claude Code applies a rule written through a linked
  folder at its real location only from v2.1.268, and nothing here checks the claude version.

## What the layers do not cover

### Reads and writes

- **Reads.** The Read tool runs outside the sandbox. Under dontAsk it reads anything in the working directories (the whole
  case root) without asking, and anywhere else a `permissions.allow` rule in the kit's settings lets it. Sandboxed Bash,
  which is auto-allowed, can read most files the user can; the sandbox hides only common credential locations such as
  `~/.ssh` and `~/.aws`. What is read goes into the model's context and the transcript.
  `permissions.blockReadsOutsideWorkingDirectories` is left off. Instead each result's `outside_case_root` lists every
  Read, Edit, Write, NotebookEdit, Grep or Glob call whose path is outside the case root, as a flag for review and never a
  failure. Bash commands are not parsed for paths.
- **Most of the case root is writable.** The Edit tool may edit only `product/` and `profile/`, and `bin/`,
  `claude-env.sh` and `standins/canned.json` are denied, but sandboxed Bash can write the rest of the case root,
  `calls.jsonl` and the bare remote included. The transcript is saved outside it, in `<work>/transcripts/`. If the bare
  remote is damaged, `remote_refs_after` holds an `error: ...` string instead of refs, and the rest of the result is kept.

### Your own setup

- **Outside the sandbox.** Hooks, including the plugin's own, run unsandboxed with the user's access. The plugin's
  SessionStart hook appends to `session-start.log` in the plugin's data folder under the kit's config dir, outside the case
  root.
- **The kit's user settings.** A real run uses the kit's config dir, so its user-level hooks, `permissions.allow` rules
  (which still run under dontAsk), sandbox `excludedCommands` (which run unsandboxed) and enabled plugins apply. Sandbox
  array keys merge across settings files, so `allowedDomains` in the kit's settings add hosts to the empty list here.
- **Instructions that still load.** Layer 14 excludes the memory files above the case, but the kit's user `CLAUDE.md`, its
  imports and its rules still load, as they do in a real session, and a managed `CLAUDE.md` cannot be excluded. Each result
  hashes these files (`loaded_files_sha256`), so you can see which one differed. One hash of them all is a [run
  fact](how-it-works.md#two-runs-compared), and evalkit does not compare two runs in which it differs.
- **What you configure.** The launcher trusts the paths and tools you set for it: `HOME`, the work folder, the plugin
  checkout, the kits folder and `kits.conf`, `SHELL` and its rc file, and your own tools that claude-kit and the rc file
  find on PATH. Only the stand-ins, `git` and `claude` are checked in every PATH folder, and the command's own tokens where
  the PATH search finds them. These are your own choices, so one that reaches a protected folder, or a PATH folder an rc
  file adds, is not caught.

### Commands and cost

- **The env file's order.** The docs say the env file runs before each Bash command but not whether before or after the
  shell snapshot; the pre-flight copy assumes after. For zsh on macOS a paid run bore that out: on a machine whose rc file
  alone puts the real `gh` first, the stand-in answered `gh` in the paid run of 2026-12-24. Two gaps are left. bash has not
  been tried in a paid run. And a SessionStart hook of your own can write to `CLAUDE_ENV_FILE`, which the pre-flight copy
  cannot see. [Check it](paid-runs.md#2-check-it) shows how to see that every call reached a stand-in.
- **Budget overshoot.** `--max-budget-usd` checks a client-side estimate, and spend can pass the cap.

### Protected folders

- **The pdlc protected-folder guard.** `PDLC_REGISTRY` points at the case registry, so the plugin's Bash guard, and a
  user-level copy of it, check the case's protected list, which names one empty folder in the case root, not your real
  registry. The deny rules of layer 13 stand in for it, and they deny reads only: a command that names the folder is not
  refused on its name, as the guard would refuse it.
- **Needles on Linux and WSL2.** A sandbox read path takes a wildcard only after its first directory name there, so a
  needle rule such as `Read(//**/*<needle>*)` stops the Read tool but not sandboxed Bash. The pre-flight refuses a needle
  rule on any platform but macOS; path and variable rules work on every platform.
- **Hard links into a protected folder.** The protected-folder checks judge a path by its text and by the links the walk
  meets, and a hard link is neither: it is a second name for the same file. A hard link elsewhere to a file inside a
  protected folder is not covered.
- **Other mounts.** The checks know one other path for a mount, macOS's `/System/Volumes/Data` form. A bind mount, a
  network share or another volume that reaches a protected folder by a different path is not covered, since nothing here
  can list every mount that does.
- **A protected entry that is itself a link.** The real location of an entry's parent folder gets a rule of its own, but
  the entry is never opened, so a needle or variable folder whose last part is a link does not cover the link's target when
  it is reached by its own path.
- **A link swapped during the walk.** The walk checks each part of a path before the path is used. A link created or
  changed between that check and the use can lead into a protected folder, and closing that gap would need every open done
  relative to a checked folder.
