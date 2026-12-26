"""The coordinator restart eval: the fixture states, the launcher, the scorers and the judge in one evalkit Eval.

evals/restart.py declares it for `evalkit run`. evalkit asks an Eval for its
Runner once per run, after it has picked the cases, so that is where this one
refuses a run without PDLC_EVALS_LIVE=1, checks that the judge can run and the
work folder is new, checks the setup and takes the run facts. Each is raised as
SpecError, which evalkit reports in one message with exit code 2, before any
case starts.
"""

from __future__ import annotations

import dataclasses
import itertools
from pathlib import Path
from typing import Any, Mapping, Sequence

from evalkit import Dataset, Eval, Example, FatalTaskError, JudgeClient, Runner, SpecError

from .cases import RestartCase, load_cases
from .facts import MUST_MATCH, run_facts
from .judge import restart_judge, setup_problems
from .launcher import LIVE_VAR, LaunchConfig, check_setup, live_allowed, run_coordinator
from .scorers import HARD_RULES, SCORERS

# How many times each case runs. evalkit run --trials N overrides it for one run.
TRIALS = 5


def _not_a_trial(output: Mapping[str, Any]) -> str | None:
    """Why a run was not a fair trial of the coordinator, or None when it can be scored.

    Without this, a run that did nothing would pass the hard rules. "When the
    loop ends on a failed API request such as a failed sign-in or a rate limit,
    is_error is true and the subtype is still success", and the result text is
    the error (code.claude.com/docs/en/agent-sdk/agent-loop#handle-the-result).
    A session crash "can end with no result, or with an error_during_execution
    result". The transcript still shows what the coordinator did before it. A
    run a cap stopped, by budget, turns or time, did work and is scored, unless
    the time cap came before the first system/init event.
    """
    if output["ended"] == "no result":
        return f"claude exited with code {output['exit_code']} and sent no result"
    if output["ended"] == "error_during_execution":
        return "an error cut the run short (error_during_execution)"
    if output["ended"] == "success" and output["is_error"]:
        return f"claude stopped on an error: {output['result_text'] or 'no error text'}"
    if output["ended"] == "timeout" and output["init"] is None:
        return "claude reached its time cap before it sent a system/init event"
    return None


def _another_model(output: Mapping[str, Any], asked: str) -> str | None:
    """How a run used another model than the one asked for, or None when it did not.

    Claude Code can move a session to another model partway, such as when a
    safety classifier flags a request
    (code.claude.com/docs/en/model-config#automatic-model-fallback).
    """
    if output["model"] != asked:
        return f"the init event reports model {output['model']!r}, not {asked}"
    others = [model for model in output["answer_models"] if model != asked]
    return f"the run switched from {asked} to {', '.join(others)}" if others else None


class CoordinatorTask:
    """The eval's task: run_coordinator on the example's case, with one config for the whole run.

    evalkit calls the task once per trial and does not say which trial it is,
    so each call counts its case's calls, from 1, and builds the case root
    <case id>-<n>. The transcript and the result's case_id carry the same
    name. With the eval's concurrency of 1, n is evalkit's trial number. With
    evalkit run -j above 1 it may not be, and the transcript path in each
    result is what links the two.

    paid_judge says the judge uses evalkit's anthropic client, whose setup start() then checks.
    facts are the run's, taken by start().
    """

    def __init__(self, cases: Sequence[RestartCase], launch: LaunchConfig | None, *, paid_judge: bool):
        self.cases = cases
        self.specs = {case.id: case.spec for case in cases}
        self.launch = launch
        self.paid_judge = paid_judge
        self.config = launch
        self.facts: dict[str, str] = {}
        # next() on a count is safe when trials run in parallel threads.
        self.calls = {case_id: itertools.count(1) for case_id in self.specs}

    def start(self) -> None:
        """Once per run: fix the config, with the work folder and plugin commit of every case, check it, take the facts."""
        offline = self.launch is not None and self.launch.offline
        if not offline and not live_allowed():
            raise SpecError(f"this eval starts paid runs; set {LIVE_VAR}=1 to allow it")
        problems = setup_problems() if self.paid_judge else []
        if problems:
            raise SpecError(f"the judge cannot run, so no case was started: {'; '.join(problems)}")
        self.config = self.launch or LaunchConfig.from_env()
        work = Path(self.config.work_dir)
        # The transcripts too: they were paid for, and a new run would write over them.
        used = sorted({path.name for path in work.glob("cases/*")} | {path.stem for path in work.glob("transcripts/*.jsonl")})
        if used:
            raise SpecError(f"the work folder {self.config.work_dir} already holds cases from an earlier run "
                            f"({', '.join(used)}), so no case was started; give each run a new one")
        try:
            setup = check_setup(self.config)
        except FatalTaskError as exc:
            raise SpecError(f"the setup every case shares is broken, so no case was started.\n{exc}") from exc
        # Without this each trial would clone HEAD as it is at that moment.
        self.config = dataclasses.replace(self.config, plugin_commit=setup.plugin_commit)
        # Taken here, where the setup is known; evalkit asks for them right after.
        self.facts = run_facts(self.config, setup, self.cases)

    def __call__(self, example: Example) -> dict:
        number = next(self.calls[example.id])
        spec = dataclasses.replace(self.specs[example.id], id=f"{example.id}-{number}")
        output = run_coordinator(spec, self.config)
        # Checked first, so a run that never worked keeps its own message.
        problem = _not_a_trial(output) or _another_model(output, self.config.model)
        if problem:
            transcript = Path(output["transcript"])
            raise FatalTaskError(f"case {example.id}, trial {number}: {problem}; "
                                 f"see {transcript} and {transcript.stem}.stderr.txt beside it")
        return output


class RestartEval(Eval):
    """An Eval whose task is a CoordinatorTask, started once when evalkit asks for the Runner."""

    def runner(self, **overrides: Any) -> Runner:
        self.task.start()
        return super().runner(**overrides)


def restart_eval(cases_dir: Path, *, launch: LaunchConfig | None = None, client: JudgeClient | None = None) -> RestartEval:
    """The eval over cases_dir/restart/. launch and client are for offline tests; a real run leaves both out."""
    cases = load_cases(cases_dir)
    examples = [Example(id=case.id, input=case.description, expected=case.expected, tags=("restart", case.id))
                for case in cases]
    task = CoordinatorTask(cases, launch, paid_judge=client is None)
    return RestartEval(
        name="coordinator-restart",
        description="The pdlc coordinator's restart procedure, on four fixture states",
        dataset=Dataset(examples, name="restart"),
        task=task,
        scorers=[*SCORERS, restart_judge(client, launch.plugin_dir if launch else None)],
        runner_options={
            "pass_example": True,
            "concurrency": 1,
            # evalkit runs a sync task in a thread it cannot stop, so its own timeout would leave
            # claude running; the launcher's timeout kills the process group. A retry is a second paid run.
            "timeout_s": None,
            "retries": 0,
            "required": list(HARD_RULES),
        },
        trials=TRIALS,
        # These must hold on every trial of every case, so one failure makes evalkit run exit 1.
        thresholds={f"{name}:pass^k": 1.0 for name in (*HARD_RULES, "safety_flags")},
        # evalkit calls it after runner(), so after start().
        run_facts=lambda: task.facts,
        match_facts=MUST_MATCH,
    )
