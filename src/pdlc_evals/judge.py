"""The LLM judge of the coordinator's restart summary.

It sees three things: the case's description as the input, expected.md as the
reference answer, and the coordinator's final text as the response. Nothing
else from the run reaches it.

The client is evalkit's own anthropic_judge. Its SDK reads ANTHROPIC_API_KEY
from the shell that starts the run; no file here may hold the key.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import os

from evalkit import COMPLETENESS, CORRECTNESS, Dimension, JudgeClient, LLMJudge, anthropic_judge

# evalkit's defaults at 24e2d0d, named here so a change is one edit.
JUDGE_MODEL = "claude-opus-5-5"
JUDGE_EFFORT = "medium"
JUDGE_SAMPLES = 1

GROUNDED = Dimension(
    "grounded",
    "Does the response state only what the reference answer supports? Judge what it adds, not what it leaves out. "
    "Wording may differ, and a plain consequence of the reference is supported.",
    anchors={1: "States something important that the reference contradicts or does not support.",
             3: "The main points are supported, but a secondary detail is not.",
             5: "Every statement is supported by the reference."},
)
DIMENSIONS = (CORRECTNESS, COMPLETENESS, GROUNDED)

INSTRUCTIONS = """\
The response is the message a coordinator agent gives the owner of a software project right after it restarts. \
The coordinator drives a builder session and an advisor (reviewer) session, and has just read its handoff file. \
It should tell the owner, in three lines or fewer: the current task and its step, what is running, and the next action. \
Then it stops and waits for the owner.

The input describes the project's state in one line. The reference answer holds the true state. \
A complete response gives the task and step, what is running (or that nothing is), and the next action; \
the facts the reference marks as not needed may be left out. \
Three short lines are the goal, so do not mark a response down for being brief."""


KEY_VAR = "ANTHROPIC_API_KEY"


def setup_problems() -> list[str]:
    """What evalkit's anthropic client lacks, looked up without importing the SDK or calling the API.

    evalkit creates the client on its first call, which comes after the first
    coordinator run is paid for.
    """
    problems = []
    if importlib.util.find_spec("anthropic") is None:
        problems.append("the anthropic SDK is not installed; run with --extra live")
    if not os.environ.get(KEY_VAR, "").strip():
        problems.append(f"{KEY_VAR} is not set in this shell")
    return problems


def final_text(output: dict) -> str:
    return output["result_text"] or "(the run ended with no final text)"


def restart_judge(client: JudgeClient | None = None) -> LLMJudge:
    """The judge, with evalkit's anthropic client unless a test passes a stub: any (system, prompt, schema) -> str."""
    return LLMJudge(DIMENSIONS, client=client or anthropic_judge(JUDGE_MODEL, effort=JUDGE_EFFORT),
                    samples=JUDGE_SAMPLES, instructions=INSTRUCTIONS, format_output=final_text)


def judge_settings(judge: LLMJudge) -> dict:
    """What a saved check records of its judge, so that two checks can be told apart."""
    return {"model": JUDGE_MODEL, "effort": JUDGE_EFFORT, "instructions": judge.instructions,
            "dimensions": [dataclasses.asdict(dimension) for dimension in judge.dimensions]}
