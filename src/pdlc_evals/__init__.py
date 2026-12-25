"""pdlc-evals: evals for the agent behavior of the pdlc Claude Code plugin.

The first eval is the coordinator restart test. Each case builds a made-up
project (caseroot), runs the coordinator headless in it through the safe
launcher (launcher.run_coordinator), and records what it did. Stand-in
commands (standins) take the place of rex, wf-session, wf-check, gh and ssh,
so a run never reaches real sessions, real repos or GitHub.
"""
