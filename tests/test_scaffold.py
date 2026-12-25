"""The pinned evalkit installs and exposes what the launcher needs."""

import evalkit


def test_pinned_evalkit_exposes_runner_and_fatal_task_error():
    assert issubclass(evalkit.FatalTaskError, Exception)
    assert callable(evalkit.Runner)
