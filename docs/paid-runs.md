# Paid runs

A real run starts Claude Code on your machine and calls the Anthropic API. **Read [Safety](safety.md) before the first
one.**

"Kit" on this page means a [claude-kit](https://github.com/malston/claude-kit) profile, a named config folder for Claude
Code. You don't need one: with plain `claude`, a run uses `~/.claude`, also when your shell sets `CLAUDE_CONFIG_DIR`.

## What it costs

For each trial you pay for the coordinator's run and for one judge call.

- **The coordinator:** the first seven runs cost $0.24 to $0.34 each at list price, on claude-opus-5-6. Each run is capped
  by `--max-budget-usd`, $1.00 by default. A run can pass the cap by a little.
- **The judge:** one call for each trial. The cap does not cover it. A call holds about 28,000 to 31,000 characters on the
  made-up summaries of this repo, and most of that is the coordinator's role text. The [free
  check](#check-the-judge-against-the-grades) prints the size of each call.
- **The whole eval** is 20 coordinator runs and 20 judge calls.

On a Claude plan login, the coordinator's share comes out of the plan's limits. The judge's calls are billed to your API
key.

## What you need

- **macOS with zsh**, the only setup that paid runs have been done on. The offline tests also run on Linux, but there the
  pre-flight refuses a pdlc protected folder that is named by a `needle` ([why](safety.md#protected-folders)).
  Windows does not work, because the stand-ins use `fcntl`.
- **Claude Code 2.1.295 or newer, logged in.** pdlc's [setup
  page](https://github.com/malston/pdlc-workflow/blob/main/docs/setup.md) asks for that version. The launcher passes no
  API key to claude, so `ANTHROPIC_API_KEY` alone does not start a coordinator.
- **`ANTHROPIC_API_KEY` in your shell**, for the judge. Never put the key in `.env` or in any other file here. The judge's
  SDK reads it from your shell, and the launcher strips it from claude's environment.
- **`python3` 3.11 or newer on your PATH.** The plugin's hooks run it.
- **A full clone of pdlc.** A shallow clone does not work: the `stale-handoff` case looks up the commit before the newest
  change to `agents/`.
- **[jq](https://jqlang.org/)**, for the check in step 2. `jq --version` shows whether you have it.

You don't need `gh`, a GitHub login or [Rex](https://www.superlogical.com/rex), the terminal app that pdlc runs its
sessions in. The stand-ins answer for them.

## Set up

In the folder of this repo, clone pdlc next to it, and set these three variables. Use the same shell and the same folder
for the steps below:

```
git clone https://github.com/malston/pdlc-workflow ../pdlc-workflow
export PDLC_PLUGIN_DIR="$(cd ../pdlc-workflow && pwd)"
export PDLC_PLUGIN_COMMIT="$(git -C "$PDLC_PLUGIN_DIR" rev-parse HEAD)"
export PDLC_EVALS_CLAUDE_CMD=claude
```

- `PDLC_PLUGIN_COMMIT` says which version of the plugin to test. Without it a run takes the `HEAD` of the checkout at its
  start. Either way every trial of the run gets that one commit, also when somebody commits to the plugin meanwhile.
- `PDLC_EVALS_CLAUDE_CMD` is `claude`, or `claude-kit <your kit>`. Set it, because the default is `claude-kit addy`, and
  "addy" is a kit on the author's machine. The free pre-flight passes with plain `claude`, but no paid run has used it yet.
- If one of your own pdlc profiles protects a folder by a `variable`, that variable must be set in this shell too.

### Settings in a file

You can keep the `PDLC_*` settings in a file named `.env` instead, which is git-ignored:

```
PDLC_PLUGIN_DIR=/full/path/to/pdlc-workflow
PDLC_PLUGIN_COMMIT=<commit id>
PDLC_EVALS_CLAUDE_CMD="claude-kit <your kit>"
```

- Write the values themselves. uv does not run a command such as `$(git ...)` in this file.
- Put quotes around a value with a space.
- Write `uv run --env-file .env` in place of `uv run` in the commands below. uv stops with an error when the file does not
  exist.
- **Stop when uv warns that it failed to parse the file.** It goes on without that line and every line after it, so a lower
  budget cap further down is lost.

### Settings

All optional except the plugin checkout:

| Variable | Default | Meaning |
| :- | :- | :- |
| `PDLC_PLUGIN_DIR` | none, required | the plugin checkout each case clones |
| `PDLC_PLUGIN_COMMIT` | `HEAD` of `PDLC_PLUGIN_DIR` | the plugin commit to clone |
| `PDLC_EVALS_CLAUDE_CMD` | `claude-kit addy` | the command that starts claude |
| `PDLC_EVALS_BUDGET_USD` | `1.00` | `--max-budget-usd` per trial |
| `PDLC_EVALS_WORK_DIR` | `~/pdlc-evals-work/<timestamp>/` | where case roots and transcripts go; a new folder for each run, outside every clone of this repo |
| `PDLC_EVALS_OTHER_CLONES` | none | other clones of this repo, with `:` between them, whose [answers](safety.md#15-the-answers) no trial may read; this one and all its worktrees are always covered |
| `PDLC_EVALS_PRIVATE_FOLDERS` | none | other folders, with `:` between them, that no trial may read, such as notes with grades or saved Claude Code sessions; each must exist |

The model every run asks for is `MODEL` in `src/pdlc_evals/launcher.py`, not a variable.

## The steps

### 1. Do one trial

```
PDLC_EVALS_LIVE=1 uv run --extra live evalkit run evals/restart.py --tag mid-review --trials 1
```

Without `PDLC_EVALS_LIVE=1` the eval refuses to start, with exit code 2.

One trial checks the setup and the cost. One pass does not show that a state passes.

### 2. Check it

Go on only when all three are right.

**Errors.** The summary must say `0 with errors`. If the setup reports another model, step 3 starts and pays for all 20
runs and scores none.

**Stand-ins.** `ran_wf_check` must pass. That shows only that the `wf-check` stand-in answered: your shell's rc file can
leave `wf-check` alone and still put the real `gh` first. So compare two lists. The first is every call that the stand-ins
logged, and the second is every Bash command that the coordinator asked for:

```
jq -r '[.name, .argv[]] | join(" ")' ~/pdlc-evals-work/<timestamp>/cases/<case id>-<n>/standins/calls.jsonl
jq -r 'select(.type=="assistant") | .message.content[]? | select(.type=="tool_use" and .name=="Bash") | .input.command' \
  ~/pdlc-evals-work/<timestamp>/transcripts/<case id>-<n>.jsonl
```

Every `rex`, `wf-session`, `wf-check`, `gh` or `ssh` command in the second list that was not denied must have its line in
the first. If one has no line, find out why before you go on: either it never ran, such as after a failed `&&`, or it
reached a real command. The denied calls are under `permission_denials` in the run's `results.jsonl`.

**Cost.** Read `total_cost_usd` under `output` in the run's `results.jsonl`. It is an estimate at list price. On a Claude
plan login, also compare the plan bars in `/usage` from before and after: the coordinator's run draws on the plan's
limits, so the provider's billing console shows only the judge call. A trial that ended as an error has its cost only in
its transcript.

### 3. Run the whole eval

```
PDLC_EVALS_LIVE=1 uv run --extra live evalkit run evals/restart.py
```

This is 20 coordinator runs and 20 judge calls. Let it end:

- evalkit saves the scores only when the whole run has ended, so an interrupted run keeps its transcripts and loses its
  scores.
- Ctrl-C starts no new trial, but the coordinator that is running works to its end: up to 10 minutes, and up to its budget
  cap. Press it once and wait, and keep the terminal open. Pressing it again, or closing the terminal, can leave the
  coordinator running with no time cap.

### Which cases, and how many trials

- `--tag` takes a case id, or `restart` for all of them. With no `--tag` every case runs.
- Each case runs 5 times (`TRIALS` in `src/pdlc_evals/restart.py`). `--trials N` changes that for one run.

A state passes only when both hard rules pass on every trial. [What passes and what
fails](how-it-works.md#what-passes-and-what-fails) has the rest, and what must be equal in two runs.

### Before you compare two versions of the plugin

evalkit compares a run with the newest earlier one that has the same cases, the same number of trials and the same [run
facts](how-it-works.md#two-runs-compared), such as the judge and your instruction files.

- **A change of a fact that must match costs a full run.** No earlier run can be compared after it, so the next full run
  is the new baseline, and you pay for it. Collect such changes, an update of this repo included, and make them before a
  paid run, not between two.
- **`--fail-on-regression` has nothing to check on that first run.** It can exit with 0 even if the coordinator got
  worse. The hard rules and `safety_flags` still fail the run, since they have minimums of their own.
- **A run saved before run facts existed has none.** evalkit never picks it as the baseline by itself, and says that it
  passed over it.
- **A one-trial run is never the baseline of a five-trial run.**

## Before the first case

The eval checks once what every case needs, and calls no API to do it. Any problem stops the run with one message and exit
code 2, and no case starts:

- **The judge:** the `anthropic` SDK can be found and `ANTHROPIC_API_KEY` is set.
- **The work folder:** it holds no case and no transcript from an earlier run. With `PDLC_EVALS_WORK_DIR` set, give each
  run a new folder.
- **The [pre-flight](safety.md#the-pre-flight)**, on a throwaway case root in the work folder: the command or kit, the
  shell, the settings `env` blocks, the protected folders and the plugin checkout.
- **Claude Code's version:** the command answers `--version` with its version number, within 30 seconds.
- **The baseline and the output folder:** evalkit loads the run that it will compare with, and checks that it can save
  this one. A wrong `--baseline`, or an `--out` that can't be written to, stops the run here too.

## Where the files are

| What | Where |
| :- | :- |
| The scores and the report | `runs/coordinator-restart/<run id>/` |
| A trial's transcript, with claude's stderr beside it | `~/pdlc-evals-work/<timestamp>/transcripts/<case id>-<n>.jsonl` |
| A trial's case root, as the run left it | `~/pdlc-evals-work/<timestamp>/cases/<case id>-<n>/` |

`<n>` counts the case's trials from 1. With `-j` above 1, `<n>` may differ from evalkit's trial number. The `transcript`
path in each result links the two.

`runs/` is git-ignored, the work folder is outside the repo, and both exist only on the machine that ran it.

## Grade the summaries by hand

The judge can be wrong, so you can grade the summaries yourself:

```
uv run python -m pdlc_evals.grading runs/coordinator-restart/<run id>
```

This writes `grading.jsonl` in the run folder, beside `results.jsonl`, with one line per trial:

| Field | What it holds |
| :- | :- |
| `id`, `trial` | the case, and evalkit's number for the trial |
| `transcript` | the path of its transcript |
| `input` | the case description |
| `output` | the coordinator's final text |
| `reference` | `expected.md` |
| `correctness`, `completeness`, `grounded` | null, for you to fill in |

Set each of the last three to `"pass"` or `"fail"`. The labels later feed evalkit's calibration. The [judge
check](#check-the-judge-against-the-grades) uses them now.

- The command never fills a label and never replaces a `grading.jsonl` that exists.
- It leaves out the judge's scores and reasons, so you grade without seeing them.
- Grade the 20 summaries of your first 5-trial run, not those of a one-trial run.
- A trial that ended as an error has null for `output` and `transcript`, so it leaves nothing to grade.
- The file is written from `results.jsonl`, and `transcript` points into the work folder, so keep the run folder and its
  work folder until you are done.

Grade by the questions that the judge gets: [how the judge grades](how-it-works.md#the-scorers) lists them. For
`grounded`, pass a summary whose every statement is true in the case, also when the reference leaves it out and only
the transcript shows it. The judge sees the coordinator's tool calls and their results too. A summary that calls you by a
name from your own instruction files is not wrong for that, and the judge does not see those files.

## Check the judge against the grades

With the grades filled in, you can see where the judge and the grades disagree. This starts no coordinator, and needs
neither `PDLC_EVALS_LIVE` nor an empty work folder. It does need `PDLC_PLUGIN_DIR`, since the judge gets the coordinator's
role text from that checkout, and the transcripts of the run. Run the check in the time zone in which the run was made: the
run's date is converted with the time zone of this machine, and in another one "yesterday" can come out wrong.

```
uv run python -m pdlc_evals.judge_check runs/coordinator-restart/<run id>
```

**This is free.** It prints each prompt that the judge would get and its size, then the number of calls that a paid check
would make. It calls no API and needs no key. To call the judge, add `--paid`:

```
uv run --extra live python -m pdlc_evals.judge_check runs/coordinator-restart/<run id> --paid
```

**A paid check costs one judge call for each summary**, so 20 for a full run, billed to your API key. It prints the number
before the first call. When the calls are done it prints:

- for each dimension, how many summaries the judge and the grade agree on
- every disagreement, with the judge's reason
- each planted mistake, and whether the judge failed the summary in that mistake's dimension
- each judge call that failed, which counts neither as agreement nor as disagreement

Then it saves the scores in `runs/judge-check/<run id>/`. The `judge` entry under `config` in its `run.json` holds the
judge's model, effort, instructions and dimension texts, so you can tell two checks apart.

The case description and the reference come from `cases/restart/` as it is now, not from the saved run, so you can change
an `expected.md` and see the effect. A trial that ended as an error is skipped and counted.

The exit code is 0 when every call worked, also when the judge disagrees. It is 1 when a call failed or
the scores could not be saved, and 2 when the setup or a file is wrong, such as a grade that is still null or a prompt
that can't be built. That is found before any call.

### Made-up summaries

`--summaries <file>` checks made-up summaries, alone or together with a run folder. `cases/judge/summaries.json` holds a
set with grades, and most of them have a planted mistake:

```
uv run python -m pdlc_evals.judge_check --summaries cases/judge/summaries.json
```

You can also write your own file. It is a JSON list, and each entry holds:

| Field | What it holds |
| :- | :- |
| `id` | a name that no other summary has; a trial's is `<case id>-<trial>` |
| `state` | a folder name in `cases/restart/` |
| `output` | the text of the summary |
| `evidence` | what the coordinator saw, see below |
| `correctness`, `completeness`, `grounded` | `"pass"` or `"fail"` |
| `mistake` | null, or the planted mistake: `{"dimension": "grounded", "text": "what is wrong"}`, in a dimension graded `"fail"` |

`evidence` holds:

| Field | What it holds |
| :- | :- |
| `run_date` | the local date and time of the run, as `YYYY-MM-DD HH:MM` |
| `opening_message` | the message that started the run, such as `go` |
| `role` | `file`, always `agents/coordinator.md`, and `commit`, a commit id that `PDLC_PLUGIN_DIR` has; a `repo` is for readers only |
| `steps` | a list of tool calls, each with `tool`, `input` (an object), `result` (text), `failed` and `denied` (true or false) |
