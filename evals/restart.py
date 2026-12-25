"""The coordinator restart eval. Every run is paid; see docs/paid-runs.md.

    PDLC_EVALS_LIVE=1 uv run --extra live evalkit run evals/restart.py --tag mid-review --trials 1

Without --trials 1 the case runs five times, each one paid for.
"""

from pathlib import Path

from pdlc_evals.restart import restart_eval

restart = restart_eval(Path(__file__).resolve().parent.parent / "cases")
