# Development

## The files

```
src/pdlc_evals/
  standins.py   stand-ins for rex, wf-session, wf-check, gh and ssh
  caseroot.py   builds one fresh case root per trial
  launcher.py   run_coordinator(): the safe launcher, the eval's task function
  protected.py  Read deny rules for the user's pdlc protected folders
  answers.py    Read deny rules for the folders that hold the answers
  provenance.py the instruction and settings files a run loads, hashed
  cases.py      reads cases/ into the specs caseroot.py builds
  transcript.py what the agent said and ran, read from a transcript
  scorers.py    the deterministic scorers
  evidence.py   what the judge sees of a run besides the summary
  judge.py      the LLM judge and its settings
  facts.py      the run facts: what must be equal in two runs to compare them
  restart.py    the eval: cases, launcher, scorers and judge together
  grading.py    writes the file for grading summaries by hand
  judge_check.py  compares the judge with summaries that have grades
tests/          offline tests; fake_claude.py stands in for the paid model
cases/          the made-up project (project/) and the states of it (restart/<case id>/);
                judge/summaries.json holds made-up summaries with grades, for judge_check.py
evals/          the eval spec, for evalkit run
work/           case roots and transcripts of older runs, git-ignored; newer ones are in ~/pdlc-evals-work/
runs/           saved evalkit runs, git-ignored
```

## The offline tests

```
uv run --extra dev pytest
```

Every test is offline: none starts a real `claude` or `claude-kit`, calls the Anthropic API, or reaches GitHub. To install
the dependencies, uv fetches evalkit, a public repo, over https at a pinned commit.

Four tests run only when `PDLC_PLUGIN_DIR` is set to a full clone of
[pdlc](https://github.com/malston/pdlc-workflow). They run the plugin's own `hooks/print_rules.py` on each case, and need
Python 3.11 or later. Otherwise they are skipped.

`tests/live_access_check.py` is not one of them: it starts the real `claude`, with a fake API on this machine, so it is free
too. Run it after a change to the case settings or the launcher:

```
PDLC_PLUGIN_DIR=<checkout> uv run --extra dev python tests/live_access_check.py
```

CI runs the tests on Linux, on Python 3.10 and 3.15.
