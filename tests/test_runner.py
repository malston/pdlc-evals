"""evalkit's Runner, from the pinned commit, drives run_coordinator end to end."""

import dataclasses
import sys

from evalkit import Runner, dataset_from_records, scorer

from pdlc_evals.launcher import LaunchConfig, run_coordinator
from test_launcher import FAKE_CLAUDE, SPEC


def config(tmp_path, scenario, plugin_dir):
    return LaunchConfig(
        command=("env", f"FAKE_CLAUDE_SCENARIO={scenario}", sys.executable, str(FAKE_CLAUDE)),
        work_dir=tmp_path / "work",
        plugin_dir=plugin_dir,
        timeout_s=60.0,
        grace_s=5.0,
        offline=True,
    )


@scorer(blocking=False)
def ended_cleanly(example, output):
    return output["ended"] == "success"


def test_runner_runs_a_one_case_dataset_through_the_launcher(tmp_path, plugin_source):
    source, _ = plugin_source
    launch = config(tmp_path, "restart-good", source)
    specs = {SPEC.id: SPEC}
    dataset = dataset_from_records([{"id": SPEC.id, "input": SPEC.id}], name="coordinator-restart")

    result = Runner(lambda case_id: run_coordinator(specs[case_id], launch), [ended_cleanly], concurrency=1).run(dataset)

    assert result.config["concurrency"] == 1
    assert result.errors == []
    assert result.case_pass_rate == 1.0
    [row] = result.results
    assert row.output["case_id"] == SPEC.id
    assert row.output["result_text"].count("\n") == 2


def test_a_preflight_failure_is_recorded_on_the_case_and_never_retried(tmp_path, plugin_source):
    source, _ = plugin_source
    launch = config(tmp_path, "restart-good", source)
    bad = dataclasses.replace(launch, command=(*launch.command, "--dangerously-skip-permissions"))
    dataset = dataset_from_records([{"id": SPEC.id, "input": SPEC.id}], name="coordinator-restart")

    result = Runner(lambda case_id: run_coordinator(SPEC, bad), [ended_cleanly], concurrency=1, retries=2,
                    backoff_s=0).run(dataset)

    [row] = result.results
    assert row.attempts == 1
    assert row.error.startswith("FatalTaskError: pre-flight failed for case restart-basic")
    assert "--dangerously-skip-permissions" in row.error
